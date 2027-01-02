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
        "move",
        "batch_move",
        "merge_folder",
        "favorite",
        "update_metadata",
        "set_article_cover",
    ] = Field(..., description="操作")
    image_ids: list[int] = Field(default_factory=list, description="图ID集")
    image_id: int | None = Field(default=None, gt=0, description="图ID")
    folder_id: int | None = Field(default=None, ge=0, description="目标目录(0未分类)")
    source_folder_id: int | None = Field(default=None, gt=0, description="源目录")
    moves: list[dict[str, Any]] = Field(default_factory=list, description="批量移动组")
    parent_id: int = Field(default=0, ge=0, description="父目录")
    name: str = Field(default="", description="目录名")
    display_name: str = Field(default="", description="标题")
    description: str | None = Field(default=None, description="简介")
    is_favorite: bool | None = Field(default=None, description="收藏")
    article_id: int | None = Field(default=None, gt=0, description="文章ID")
    fit: Literal["cover", "contain"] = Field(default="cover", description="裁切")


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
            f" | 目录: {folder_label}{desc_part} | URL: {img.get('url', '')}"
        )
    if data.get("next_cursor"):
        lines.append(f"\n（还有更多图片，下页游标 before={data['next_cursor']}）")
    lines.append(
        "\n提示：向用户展示图片时，URL 必须**逐字原样照抄**上方 `URL:` 字段"
        "（例如 `/api/public/media/...` 或完整的 `https://...`），写成 Markdown 图片 "
        "`![标题](原样URL)` 并附 `[查看原图](原样URL)`；"
        "严禁自行给 `/api/public/media/...` 拼接外部图床域名，也不要用反引号包裹 URL。"
    )
    return "\n".join(lines)


async def fetch_admin_gallery(
    client: BlogV1Client,
    *,
    query: str = "",
    status: str = "",
    limit: int = 60,
    before: int | None = None,
    config: RunnableConfig | None = None,
) -> str:
    params: dict[str, Any] = {"q": query or None, "limit": max(1, min(int(limit), 100))}
    if before is not None:
        params["before"] = before
    params.update(_parse_gallery_status(status))
    res = await client.get("/api/v1/admin/gallery", params=params, config=config)
    if not res.ok:
        return f"读取后台图库失败：{res.error_message}"
    return _format_gallery_snapshot(res.data if isinstance(res.data, dict) else {})


def _normalize_batch_moves(
    moves: list[dict[str, Any]] | None,
) -> tuple[list[dict[str, Any]], str | None]:
    if not moves:
        return [], "batch_move 必须提供非空的 moves 列表，每项形如 {folder_id, image_ids}。"
    cleaned: list[dict[str, Any]] = []
    for item in moves[:20]:
        if not isinstance(item, dict):
            return [], "moves 中每项必须为 {folder_id, image_ids} 对象。"
        fid = item.get("folder_id")
        raw_ids = item.get("image_ids")
        if not isinstance(fid, int) or fid < 0 or not isinstance(raw_ids, list) or not raw_ids:
            return [], "moves 每项必须包含有效 folder_id(>=0) 与非空 image_ids 列表。"
        ids = [int(x) for x in raw_ids if isinstance(x, int) and x > 0]
        if not ids:
            return [], "moves 中的 image_ids 必须包含正整数图片编号。"
        cleaned.append({"folder_id": fid, "image_ids": ids})
    return cleaned, None


def _build_gallery_action_body(
    *,
    action: str,
    image_ids: list[int] | None,
    image_id: int | None,
    folder_id: int | None,
    source_folder_id: int | None,
    moves: list[dict[str, Any]] | None,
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
        ("source_folder_id", source_folder_id),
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
    elif action == "batch_move":
        normalized, err = _normalize_batch_moves(moves)
        if err is not None:
            return None, err
        body["moves"] = normalized
    elif action == "merge_folder":
        if not source_folder_id or source_folder_id <= 0 or folder_id is None or folder_id < 0:
            return None, "merge_folder 必须提供有效的 source_folder_id(>0) 与目标 folder_id(>=0)。"
    elif action == "set_article_cover":
        body["fit"] = fit
    return body, None


def _format_gallery_action_result(
    action: str,
    data: dict[str, Any],
    *,
    name: str,
    folder_id: int | None,
    source_folder_id: int | None,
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
    if action == "merge_folder":
        changed_ids = data.get("changed_ids") or []
        affected = data.get("affected", len(changed_ids))
        target_label = f"目录 #{folder_id}" if folder_id else "未分类"
        return (
            f"已将目录 #{source_folder_id} 的内容原子合并至{target_label}"
            f"（迁移 {len(changed_ids)} 张图片，总计影响 {affected} 项；源目录现已清空）。"
        )
    if action == "batch_move":
        changed_ids = data.get("changed_ids") or []
        return f"已完成批量图库分类移动，原子更新 {len(changed_ids)} 张图片（{changed_ids[:20]}）。"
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
        "batch_move",
        "merge_folder",
        "favorite",
        "update_metadata",
        "set_article_cover",
        "delete_images",
    ],
    image_ids: list[int] | None = None,
    image_id: int | None = None,
    folder_id: int | None = None,
    source_folder_id: int | None = None,
    moves: list[dict[str, Any]] | None = None,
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
        source_folder_id=source_folder_id,
        moves=moves,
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
        source_folder_id=source_folder_id,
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
            "move",
            "batch_move",
            "merge_folder",
            "favorite",
            "update_metadata",
            "set_article_cover",
        ],
        config: RunnableConfig,
        image_ids: list[int] | None = None,
        image_id: int | None = None,
        folder_id: int | None = None,
        source_folder_id: int | None = None,
        moves: list[dict[str, Any]] | None = None,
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
            source_folder_id=source_folder_id,
            moves=moves,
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
                "图库整理：建目录、移动/batch_move/merge_folder、收藏、改简介、设封面。"
            ),
            args_schema=AdminManageGalleryArgs,
        ),
    ]
