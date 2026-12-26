"""Admin AI image generation tools backed by Rust `/api/v1/admin/image-generation/*`."""

from __future__ import annotations

import asyncio
import re
from typing import Any, Literal

from langchain_core.runnables import RunnableConfig
from langchain_core.tools import BaseTool, StructuredTool
from pydantic import BaseModel, Field

from agent.v2.client import BlogV1Client

_BASE = "/api/v1/admin/image-generation"
_JOB_ID_RE = re.compile(r"^[0-9a-fA-F-]{36}$")

ImageSize = Literal["1024x1024", "1536x1024", "1024x1536"]
ImageQuality = Literal["low", "medium", "high", "auto"]
StorageKind = Literal["local", "r2"]

_STATUS_LABELS: dict[str, str] = {
    "pending": "待批准生图",
    "generating": "生成中",
    "review": "已生成待确认入库",
    "saving": "正在写入图库",
    "accepted": "已入库",
    "rejected": "已放弃",
    "failed": "生成失败",
}


class AdminImageGenManageArgs(BaseModel):
    action: Literal["options", "list", "detail", "create", "accept", "reject", "retry"] = Field(
        ...,
        description=(
            "生图管理动作：options(查模型)/list(任务列表)/detail(查状态与预览)/"
            "create(创建草稿)/accept(保留入库)/reject(放弃)/retry(失败重试)。"
        ),
    )
    job_id: str = Field(default="", description="detail/accept/reject/retry 时的任务 UUID。")
    prompt: str = Field(default="", description="create 时的画面描述提示词。")
    model: str = Field(default="", description="模型名（留空用站点默认模型）。")
    size: ImageSize = Field(
        default="1024x1024", description="尺寸：1024x1024/1536x1024/1024x1536。"
    )
    quality: ImageQuality = Field(default="auto", description="质量：low/medium/high/auto。")
    reference_ids: list[int] | None = Field(
        default=None, description="可选参考图库图片 ID 列表（最多 4 张）。"
    )
    storage: StorageKind = Field(default="local", description="accept 时的存储位置：local 或 r2。")


class GenerateImageArgs(BaseModel):
    prompt: str = Field(default="", description="画面描述提示词（新建并直接生成时必填）。")
    job_id: str = Field(
        default="", description="已有 pending 任务 UUID（若提供则直接批准该任务）。"
    )
    model: str = Field(default="", description="可选模型名，留空自动使用站点默认生图模型。")
    size: ImageSize = Field(
        default="1024x1024", description="尺寸：1024x1024/1536x1024/1024x1536。"
    )
    quality: ImageQuality = Field(default="auto", description="质量：low/medium/high/auto。")
    reference_ids: list[int] | None = Field(
        default=None, description="可选参考图库图片 ID 列表（最多 4 张）。"
    )
    wait_seconds: int = Field(
        default=25,
        ge=0,
        le=60,
        description="批准后最多等待几秒轮询结果（默认 25 秒，0 表示立即返回）。",
    )


def _valid_job_id(raw: str) -> str:
    cleaned = raw.strip()
    return cleaned if _JOB_ID_RE.fullmatch(cleaned) else ""


def _format_job(job: dict[str, Any]) -> str:
    jid = str(job.get("id") or "")
    status = str(job.get("status") or "unknown")
    status_cn = _STATUS_LABELS.get(status, status)
    req = job.get("request") if isinstance(job.get("request"), dict) else {}
    lines = [f"- 任务 `{jid}` | 状态：{status_cn} (`{status}`)"]
    if req:
        lines.append(
            f"  模型：{req.get('model', '-')} | 尺寸：{req.get('size', '-')} "
            f"| 质量：{req.get('quality', '-')}"
        )
        prompt_text = str(req.get("prompt") or "").strip()
        if prompt_text:
            clipped = prompt_text if len(prompt_text) <= 180 else prompt_text[:177] + "..."
            lines.append(f"  提示词：{clipped}")
    preview_url = job.get("previewUrl")
    if isinstance(preview_url, str) and preview_url.startswith("/api/public/image-generation/"):
        lines.append(f"  预览图：![AI生成预览]({preview_url})")
    image_id = job.get("imageId")
    if isinstance(image_id, int) and image_id > 0:
        lines.append(
            f"  已入库图片 ID：`#{image_id}`（存储：{job.get('saveStorage', 'local')}）"
        )
    if job.get("error"):
        lines.append(f"  错误信息：{job['error']}")
    if status == "review":
        lines.append(
            f"  下一步：可调用 `admin_image_generation(action='accept', job_id='{jid}')` "
            "保存到图库。"
        )
    return "\n".join(lines)


async def _resolve_default_model(
    client: BlogV1Client, model: str, config: RunnableConfig | None
) -> tuple[str, str]:
    cleaned = model.strip()
    if cleaned:
        return cleaned, ""
    res = await client.get(f"{_BASE}/options", config=config)
    if not res.ok or not isinstance(res.data, dict):
        return "", f"读取生图服务配置失败：{res.error_message or '配置不可用'}"
    if not res.data.get("configured"):
        return "", "站点尚未配置 AI 生图服务（OPENAI_IMAGE_API_KEY）。"
    default_model = str(res.data.get("defaultModel") or "").strip()
    if not default_model:
        return "", "生图服务未返回可用默认模型。"
    return default_model, ""


async def _create_draft_job(
    client: BlogV1Client,
    *,
    prompt: str,
    model: str,
    size: ImageSize,
    quality: ImageQuality,
    reference_ids: list[int] | None,
    config: RunnableConfig | None,
) -> tuple[dict[str, Any] | None, str]:
    cleaned_prompt = prompt.strip()
    if not cleaned_prompt:
        return None, "创建生图任务必须提供非空的 prompt。"
    resolved_model, err = await _resolve_default_model(client, model, config)
    if err:
        return None, err
    refs = [int(i) for i in (reference_ids or []) if int(i) > 0][:4]
    body: dict[str, Any] = {
        "prompt": cleaned_prompt,
        "model": resolved_model,
        "size": size,
        "quality": quality,
        "referenceIds": refs,
    }
    res = await client.post(f"{_BASE}/jobs", json_body=body, config=config)
    if not res.ok or not isinstance(res.data, dict):
        return None, f"创建生图草稿失败：{res.error_message or '未知错误'}"
    return res.data, ""


async def _run_accept_job(
    client: BlogV1Client,
    *,
    job_id: str,
    storage: StorageKind,
    config: RunnableConfig | None,
) -> str:
    detail = await client.get(f"{_BASE}/jobs/{job_id}", config=config)
    if not detail.ok or not isinstance(detail.data, dict):
        return f"读取生图任务 `{job_id}` 失败：{detail.error_message}"
    output_hash = str(detail.data.get("outputHash") or "").strip()
    if not output_hash:
        status = detail.data.get("status", "unknown")
        return f"任务 `{job_id}` 当前状态为 `{status}`，尚无生成结果可供入库。"
    res = await client.post(
        f"{_BASE}/jobs/{job_id}/accept",
        json_body={"version": output_hash, "storage": storage},
        config=config,
    )
    if not res.ok or not isinstance(res.data, dict):
        return f"保存生成图到图库失败：{res.error_message}"
    return "已提交生成图入库：\n" + _format_job(res.data)


async def _run_options_or_list(
    client: BlogV1Client, action: Literal["options", "list"], config: RunnableConfig | None
) -> str:
    if action == "options":
        res = await client.get(f"{_BASE}/options", config=config)
        if not res.ok or not isinstance(res.data, dict):
            return f"查询生图配置失败：{res.error_message}"
        cfg = res.data
        models = ", ".join(str(m) for m in (cfg.get("models") or [])) or "无"
        state = "已配置" if cfg.get("configured") else "未配置"
        return (
            f"AI 生图服务状态：{state} | 默认模型：{cfg.get('defaultModel') or '-'} "
            f"| 可选模型：{models} | 尺寸：1024x1024 / 1536x1024 / 1024x1536"
        )
    res = await client.get(f"{_BASE}/jobs", config=config)
    if not res.ok:
        return f"查询生图任务列表失败：{res.error_message}"
    rows = [r for r in res.data if isinstance(r, dict)] if isinstance(res.data, list) else []
    if not rows:
        return "暂无 AI 生图任务记录。"
    lines: list[str] = []
    for r in rows:
        st = str(r.get("status") or "")
        label = _STATUS_LABELS.get(st, st)
        lines.append(f"- `{r.get('id')}` [{label}] {str(r.get('title') or '').strip()}")
    return "\n".join(lines)


async def _run_job_action(
    client: BlogV1Client,
    *,
    action: Literal["detail", "accept", "reject", "retry"],
    jid: str,
    storage: StorageKind,
    config: RunnableConfig | None,
) -> str:
    if action == "detail":
        res = await client.get(f"{_BASE}/jobs/{jid}", config=config)
        if not res.ok or not isinstance(res.data, dict):
            return f"读取生图任务失败：{res.error_message}"
        return _format_job(res.data)
    if action == "accept":
        return await _run_accept_job(client, job_id=jid, storage=storage, config=config)
    if action == "reject":
        res = await client.post(f"{_BASE}/jobs/{jid}/reject", config=config)
        if not res.ok or not isinstance(res.data, dict):
            return f"放弃生图任务失败：{res.error_message}"
        return "已放弃该生图任务：\n" + _format_job(res.data)
    res = await client.post(f"{_BASE}/jobs/{jid}/retry", config=config)
    if not res.ok or not isinstance(res.data, dict):
        return f"重试生图任务失败：{res.error_message}"
    return "已创建重试草稿任务：\n" + _format_job(res.data)


async def _run_admin_image_generation(
    client: BlogV1Client,
    *,
    action: Literal["options", "list", "detail", "create", "accept", "reject", "retry"],
    job_id: str = "",
    prompt: str = "",
    model: str = "",
    size: ImageSize = "1024x1024",
    quality: ImageQuality = "auto",
    reference_ids: list[int] | None = None,
    storage: StorageKind = "local",
    config: RunnableConfig | None = None,
) -> str:
    if action == "options" or action == "list":
        return await _run_options_or_list(client, action, config)
    if action == "create":
        job, err = await _create_draft_job(
            client,
            prompt=prompt,
            model=model,
            size=size,
            quality=quality,
            reference_ids=reference_ids,
            config=config,
        )
        if job is None:
            return err
        return (
            "已创建未计费生图草稿（调用 `generate_image` 批准后才开始计费生成）：\n"
            + _format_job(job)
        )
    jid = _valid_job_id(job_id)
    if not jid:
        return f"`{action}` 操作需要有效的 36 位 UUID `job_id`。"
    return await _run_job_action(client, action=action, jid=jid, storage=storage, config=config)


async def _run_generate_image(
    client: BlogV1Client,
    *,
    prompt: str = "",
    job_id: str = "",
    model: str = "",
    size: ImageSize = "1024x1024",
    quality: ImageQuality = "auto",
    reference_ids: list[int] | None = None,
    wait_seconds: int = 25,
    config: RunnableConfig | None = None,
) -> str:
    jid = _valid_job_id(job_id) if job_id.strip() else ""
    if jid:
        detail = await client.get(f"{_BASE}/jobs/{jid}", config=config)
        if not detail.ok or not isinstance(detail.data, dict):
            return f"读取待批准生图任务 `{jid}` 失败：{detail.error_message}"
        job = detail.data
    else:
        created, err = await _create_draft_job(
            client,
            prompt=prompt,
            model=model,
            size=size,
            quality=quality,
            reference_ids=reference_ids,
            config=config,
        )
        if created is None:
            return err
        job = created
        jid = str(job.get("id") or "")

    version = str(job.get("requestHash") or "").strip()
    if not jid or not version:
        return "生图任务缺少有效的 id 或 requestHash，无法启动生成。"

    approved = await client.post(
        f"{_BASE}/jobs/{jid}/approve",
        json_body={"version": version},
        config=config,
    )
    if not approved.ok or not isinstance(approved.data, dict):
        return f"启动 AI 生图失败：{approved.error_message}"
    current = approved.data

    remaining = max(0, min(int(wait_seconds), 60))
    while remaining > 0 and current.get("status") == "generating":
        step = min(2, remaining)
        await asyncio.sleep(step)
        remaining -= step
        polled = await client.get(f"{_BASE}/jobs/{jid}", config=config)
        if polled.ok and isinstance(polled.data, dict):
            current = polled.data

    header = (
        "AI 生图已完成，请查看预览并决定是否入库："
        if current.get("status") == "review"
        else "AI 生图任务已提交执行："
    )
    return f"{header}\n{_format_job(current)}"


def build_admin_image_gen_tools(client: BlogV1Client) -> list[BaseTool]:
    """Build AI image generation management (Tier 0/1) and paid generation (Tier 2) tools."""

    async def admin_image_generation(
        action: Literal["options", "list", "detail", "create", "accept", "reject", "retry"],
        config: RunnableConfig,
        job_id: str = "",
        prompt: str = "",
        model: str = "",
        size: ImageSize = "1024x1024",
        quality: ImageQuality = "auto",
        reference_ids: list[int] | None = None,
        storage: StorageKind = "local",
    ) -> str:
        return await _run_admin_image_generation(
            client,
            action=action,
            job_id=job_id,
            prompt=prompt,
            model=model,
            size=size,
            quality=quality,
            reference_ids=reference_ids,
            storage=storage,
            config=config,
        )

    async def generate_image(
        config: RunnableConfig,
        prompt: str = "",
        job_id: str = "",
        model: str = "",
        size: ImageSize = "1024x1024",
        quality: ImageQuality = "auto",
        reference_ids: list[int] | None = None,
        wait_seconds: int = 25,
    ) -> str:
        return await _run_generate_image(
            client,
            prompt=prompt,
            job_id=job_id,
            model=model,
            size=size,
            quality=quality,
            reference_ids=reference_ids,
            wait_seconds=wait_seconds,
            config=config,
        )

    return [
        StructuredTool.from_function(
            coroutine=admin_image_generation,
            name="admin_image_generation",
            description=(
                "管理 AI 生图任务：查可用模型/任务列表/详情预览、"
                "建草稿、保留入图库(local/r2)、放弃或重试。"
            ),
            args_schema=AdminImageGenManageArgs,
        ),
        StructuredTool.from_function(
            coroutine=generate_image,
            name="generate_image",
            description=(
                "调用计费 AI 生图 API 生成图片"
                "（传 prompt 直接创建并生成，或传 pending job_id 批准；弹确认卡）。"
            ),
            args_schema=GenerateImageArgs,
        ),
    ]
