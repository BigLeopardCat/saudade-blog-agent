"""Administrator gallery/album inspection & management tool (`/api/v1/admin/gallery*`)."""

from __future__ import annotations

from typing import Any, Literal

from langchain_core.runnables import RunnableConfig
from langchain_core.tools import BaseTool, StructuredTool
from pydantic import BaseModel, Field

from agent.v2.client import BlogV1Client
from agent.v2.tools.me import make_idempotency_key


class AdminManageGalleryArgs(BaseModel):
    action: Literal[
        "create_folder",
        "delete_folder",
        "move",
        "favorite",
        "update_metadata",
        "set_article_cover",
        "delete_images",
    ] = Field(
        ...,
        description=(
            "图库管理动作：create_folder（新建相册目录）、delete_folder（删除空目录，需确认）、"
            "move（移动图片到目录，folder_id=0 表示未分类）、favorite（收藏/取消收藏）、"
            "update_metadata（修改单张图片名称/简介/目录/收藏）、set_article_cover（设为文章封面）、"
            "delete_images（删除未被文章/评论/头像引用的图片，需确认）。"
        ),
    )
    image_ids: list[int] = Field(
        default_factory=list,
        description="批量或单张图片编号列表（move/favorite/delete_images 时使用）。",
    )
    image_id: int | None = Field(
        default=None,
        gt=0,
        description="单张图片编号（update_metadata/set_article_cover 时使用）。",
    )
    folder_id: int | None = Field(
        default=None,
        ge=0,
        description=(
            "目标相册目录编号（move/update_metadata 时 0 表示未分类；delete_folder 时必填 >0）。"
        ),
    )
    parent_id: int = Field(
        default=0,
        ge=0,
        description="create_folder 时的父目录编号（0 表示顶层目录）。",
    )
    name: str = Field(default="", description="create_folder 时必填的相册目录名称。")
    display_name: str = Field(default="", description="update_metadata 时的新显示名称。")
    description: str | None = Field(
        default=None,
        description="update_metadata 时的图片简介/备注（传空字符串可清空）。",
    )
    is_favorite: bool | None = Field(
        default=None,
        description="favorite 或 update_metadata 时是否收藏（true/false）。",
    )
    article_id: int | None = Field(
        default=None,
        gt=0,
        description="set_article_cover 时必填的目标文章编号。",
    )
    fit: Literal["cover", "contain"] = Field(
        default="cover",
        description="set_article_cover 时的封面裁切模式（cover 或 contain）。",
    )


def _parse_gallery_status(status: str) -> dict[str, Any]:
    raw = status.strip().lower()
    if not raw:
        return {}
    if raw in {"local", "r2"}:
        return {"storage": raw}
    if raw in {"favorite", "favorites"}:
        return {"favorite": "true"}
    if raw in {"uncategorized", "0"}:
        return {"folder_id": 0}
    if raw.startswith("folder:"):
        num = raw.removeprefix("folder:").strip()
        if num.isdigit():
            return {"folder_id": int(num)}
    if raw.isdigit():
        return {"folder_id": int(raw)}
    return {}


def _format_gallery_snapshot(data: dict[str, Any]) -> str:
    raw_summary = data.get("summary")
    summary: dict[str, Any] = raw_summary if isinstance(raw_summary, dict) else {}
    raw_folders = data.get("folders")
    folders: list[Any] = raw_folders if isinstance(raw_folders, list) else []
    raw_images = data.get("images")
    images: list[Any] = raw_images if isinstance(raw_images, list) else []

    lines = [
        "### 图库 / 相册概览",
        (
            f"- 共 **{summary.get('total_images', len(images))}** 张图片"
            f"（本地 {summary.get('local_images', 0)} / R2 {summary.get('r2_images', 0)} / "
            f"收藏 {summary.get('favorite_images', 0)} / "
            f"未分类 {summary.get('uncategorized_images', 0)}），"
            f"相册目录 {summary.get('folder_count', len(folders))} 个"
        ),
    ]

    if folders:
        lines.append("\n**相册目录**：")
        for f in folders[:30]:
            if not isinstance(f, dict):
                continue
            parent = f.get("parent_id") or 0
            parent_note = f"（父目录 #{parent}）" if parent > 0 else ""
            lines.append(
                f"- 目录 #{f.get('id')}「{f.get('name', '')}」{parent_note}："
                f"{f.get('image_count', 0)} 张"
            )

    if not images:
        lines.append("\n当前筛选条件下暂无匹配图片。")
        return "\n".join(lines)

    lines.append("\n**图片列表**：")
    for img in images:
        if not isinstance(img, dict):
            continue
        title = str(img.get("display_name") or "").strip() or str(img.get("url") or "")
        folder_id = img.get("folder_id", 0)
        folder_label = (
            f"#{folder_id} {img.get('folder_name')}"
            if folder_id and img.get("folder_name")
            else ("未分类" if not folder_id else f"#{folder_id}")
        )
        star = " ⭐" if img.get("is_favorite") else ""
        desc = str(img.get("description") or "").strip()
        desc_part = f" — {desc[:80]}" if desc else ""
        lines.append(
            f"- 图片 #{img.get('id')} [{img.get('storage', '?')}] {title}{star}"
            f" | 目录: {folder_label}{desc_part} | `{img.get('url', '')}`"
        )
    if data.get("next_cursor"):
        lines.append(f"\n（还有更多图片，下页游标 before={data['next_cursor']}）")
    return "\n".join(lines)


async def fetch_admin_gallery(
    client: BlogV1Client,
    *,
    query: str = "",
    status: str = "",
    limit: int = 20,
    config: RunnableConfig | None = None,
) -> str:
    params: dict[str, Any] = {"q": query or None, "limit": limit}
    params.update(_parse_gallery_status(status))
    res = await client.get("/api/v1/admin/gallery", params=params, config=config)
    if not res.ok:
        return f"读取后台图库失败：{res.error_message}"
    return _format_gallery_snapshot(res.data if isinstance(res.data, dict) else {})


def _build_gallery_action_body(
    *,
    action: str,
    image_ids: list[int] | None,
    image_id: int | None,
    folder_id: int | None,
    parent_id: int,
    name: str,
    display_name: str,
    description: str | None,
    is_favorite: bool | None,
    article_id: int | None,
    fit: Literal["cover", "contain"],
) -> tuple[dict[str, Any] | None, str | None]:
    body: dict[str, Any] = {"action": action}
    optional_pairs: tuple[tuple[str, Any], ...] = (
        ("image_ids", image_ids or None),
        ("image_id", image_id),
        ("folder_id", folder_id),
        ("display_name", display_name.strip() or None),
        ("description", description),
        ("is_favorite", is_favorite),
        ("article_id", article_id),
    )
    for key, value in optional_pairs:
        if value is not None:
            body[key] = value
    if action == "create_folder":
        if not name.strip():
            return None, "新建相册目录必须提供非空的 name。"
        body["name"] = name.strip()
        body["parent_id"] = parent_id
    elif action == "set_article_cover":
        body["fit"] = fit
    return body, None


def _format_gallery_action_result(
    action: str,
    data: dict[str, Any],
    *,
    name: str,
    folder_id: int | None,
    image_id: int | None,
    image_ids: list[int] | None,
    article_id: int | None,
    fit: str,
) -> str:
    if action == "create_folder":
        raw_folder = data.get("folder")
        folder: dict[str, Any] = raw_folder if isinstance(raw_folder, dict) else {}
        return f"已创建相册目录 #{folder.get('id')}「{folder.get('name', name.strip())}」。"
    if action == "delete_folder":
        return f"已删除空相册目录 #{folder_id}。"
    if action == "set_article_cover":
        target_img = image_id or (image_ids[0] if image_ids else "?")
        return f"已将图片 #{target_img} 设为文章 #{article_id} 的封面（裁切模式：{fit}）。"
    if action == "delete_images":
        pending = data.get("cleanup_pending_ids") or data.get("changed_ids") or []
        return f"已将 {len(pending)} 张未引用图片移出图库并加入存储清理队列（{pending}）。"
    changed_ids = data.get("changed_ids") or []
    affected = data.get("affected", len(changed_ids))
    return f"已完成图库 `{action}` 操作，更新 {affected} 张图片（目标：{changed_ids}）。"


async def _run_admin_manage_gallery(
    client: BlogV1Client,
    *,
    action: Literal[
        "create_folder",
        "delete_folder",
        "move",
        "favorite",
        "update_metadata",
        "set_article_cover",
        "delete_images",
    ],
    image_ids: list[int] | None = None,
    image_id: int | None = None,
    folder_id: int | None = None,
    parent_id: int = 0,
    name: str = "",
    display_name: str = "",
    description: str | None = None,
    is_favorite: bool | None = None,
    article_id: int | None = None,
    fit: Literal["cover", "contain"] = "cover",
    config: RunnableConfig | None = None,
) -> str:
    body, err = _build_gallery_action_body(
        action=action,
        image_ids=image_ids,
        image_id=image_id,
        folder_id=folder_id,
        parent_id=parent_id,
        name=name,
        display_name=display_name,
        description=description,
        is_favorite=is_favorite,
        article_id=article_id,
        fit=fit,
    )
    if err is not None or body is None:
        return err or "图库操作参数无效。"

    res = await client.post(
        "/api/v1/admin/gallery/actions",
        json_body=body,
        config=config,
        idempotency_key=make_idempotency_key(config, f"gallery-{action}", payload=body),
    )
    if not res.ok:
        return f"图库操作失败：{res.error_message}"

    data = res.data if isinstance(res.data, dict) else {}
    return _format_gallery_action_result(
        action,
        data,
        name=name,
        folder_id=folder_id,
        image_id=image_id,
        image_ids=image_ids,
        article_id=article_id,
        fit=fit,
    )


def build_admin_gallery_tools(client: BlogV1Client) -> list[BaseTool]:
    """Build consolidated admin gallery management tool."""

    async def admin_manage_gallery(
        action: Literal[
            "create_folder",
            "delete_folder",
            "move",
            "favorite",
            "update_metadata",
            "set_article_cover",
            "delete_images",
        ],
        config: RunnableConfig,
        image_ids: list[int] | None = None,
        image_id: int | None = None,
        folder_id: int | None = None,
        parent_id: int = 0,
        name: str = "",
        display_name: str = "",
        description: str | None = None,
        is_favorite: bool | None = None,
        article_id: int | None = None,
        fit: Literal["cover", "contain"] = "cover",
    ) -> str:
        return await _run_admin_manage_gallery(
            client,
            action=action,
            image_ids=image_ids,
            image_id=image_id,
            folder_id=folder_id,
            parent_id=parent_id,
            name=name,
            display_name=display_name,
            description=description,
            is_favorite=is_favorite,
            article_id=article_id,
            fit=fit,
            config=config,
        )

    return [
        StructuredTool.from_function(
            coroutine=admin_manage_gallery,
            name="admin_manage_gallery",
            description=(
                "管理图床与相册：新建目录/单张图片移动、收藏、改名写简介、设为文章封面可直接执行；"
                "删除图片（自动校验不被文章/评论/头像引用）、删除空目录及批量移动/收藏将弹出确认卡。"
            ),
            args_schema=AdminManageGalleryArgs,
        ),
    ]
