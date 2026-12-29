"""MCP gallery image upload tool (`ops_upload_gallery_image`).

Industry-standard upload workflow for cloud MCP clients (Gemini, Claude, ChatGPT):
1. `action="create_upload_link"` (default): mints a 15-min signed single-use upload link
   supporting drag-drop, Ctrl+V clipboard paste, and raw `multipart/form-data` up to 20 MiB
   (zero Base64 JSON-RPC bloat).
2. `action="check_ticket"`: checks upload completion by `ticket_id` and returns `image_id`,
   public URL, Markdown snippet, and applied gallery/cover actions.
3. `action="upload"`: direct one-step upload when a public HTTPS `image_url` (SSRF-guarded)
   or optional small `image_base64` payload is supplied; falls back to generating an upload
   link if neither is given.
"""

from __future__ import annotations

import asyncio
import base64
import binascii
import ipaddress
import re
import socket
import time
from pathlib import PurePosixPath
from typing import Any, Literal
from urllib.parse import urljoin, urlsplit

import httpx
from langchain_core.runnables import RunnableConfig
from langchain_core.tools import BaseTool, StructuredTool
from pydantic import BaseModel, Field

from agent.v2.client import BlogV1Client
from agent.v2.tools.me import make_idempotency_key
from config.settings import settings
from mcp_servers.blog.upload_tickets import (
    DIRECT_MAX_UPLOAD_BYTES,
    create_upload_ticket,
    get_upload_ticket,
    upload_ticket_url,
)

MAX_UPLOAD_BYTES = DIRECT_MAX_UPLOAD_BYTES
_MAX_DOWNLOAD_REDIRECTS = 3
_DOWNLOAD_TIMEOUT_S = 20.0
_DATA_URI_RE = re.compile(r"^data:image/([a-zA-Z0-9.+-]+);base64,(.*)$", re.DOTALL)
_SAFE_STEM_RE = re.compile(r"[^a-zA-Z0-9._\-\u4e00-\u9fff]+")


class OpsUploadGalleryImageArgs(BaseModel):
    action: Literal["create_upload_link", "check_ticket", "upload"] = Field(
        default="create_upload_link",
        description=(
            "create_upload_link=生成15分钟一次性上传链接（默认，无需Base64，支持网页/手机"
            "拖拽、Ctrl+V粘贴或curl multipart上传，最高20MiB）；"
            "check_ticket=凭ticket_id取回刚上传的图片ID与URL；"
            "upload=已知公网HTTPS image_url时直接拉取入库。"
        ),
    )
    ticket_id: str = Field(
        default="",
        description="check_ticket 时必填：上次 create_upload_link 返回的票据编号（upl_...）。",
    )
    image_url: str = Field(
        default="",
        description="可选：公网 HTTPS 图片直链（防 SSRF 校验后自动拉取入库，无需 Base64）。",
    )
    image_base64: str = Field(
        default="",
        description="可选兼容项：仅限本地脚本/极小图传 Base64；云端对话请改用 create_upload_link。",
    )
    filename: str = Field(
        default="",
        description="可选文件名（如 rust-cover.png；留空自动按图片魔数命名）。",
    )
    storage: Literal["local", "r2"] = Field(
        default="local",
        description="存储位置：local（本站图库，默认）或 r2（Cloudflare R2 图床）。",
    )
    folder_id: int | None = Field(
        default=None,
        ge=0,
        description="可选：上传后立即归入的目标相册目录编号（>0 时生效）。",
    )
    display_name: str = Field(
        default="",
        description="可选：写入图库的中文/可读标题（方便后续检索与管理）。",
    )
    description: str = Field(
        default="",
        description="可选：图片简介/alt 描述。",
    )
    favorite: bool = Field(
        default=False,
        description="可选：是否同时收藏该图片。",
    )
    article_id: int | None = Field(
        default=None,
        gt=0,
        description="可选：上传后立即将该图片设为指定文章编号的封面。",
    )
    cover_fit: Literal["cover", "contain"] = Field(
        default="cover",
        description="设置文章封面时的显示模式：cover（铺满裁切）或 contain（完整显示）。",
    )


def sniff_image_format(data: bytes) -> tuple[str, str] | None:
    """Return `(ext, mime)` from verified binary magic bytes; rejects SVG/HTML/unknown."""
    if len(data) < 4:
        return None
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return ("png", "image/png")
    if data.startswith(b"\xff\xd8\xff"):
        return ("jpg", "image/jpeg")
    if data.startswith((b"GIF87a", b"GIF89a")):
        return ("gif", "image/gif")
    if len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return ("webp", "image/webp")
    if data.startswith(b"BM"):
        return ("bmp", "image/bmp")
    if data.startswith(b"\x00\x00\x01\x00"):
        return ("ico", "image/x-icon")
    if len(data) >= 12 and data[4:8] == b"ftyp" and data[8:12] in (b"avif", b"avis"):
        return ("avif", "image/avif")
    return None


def _decode_base64_image(raw_input: str) -> tuple[bytes | None, str]:
    text = raw_input.strip()
    match = _DATA_URI_RE.match(text)
    payload = match.group(2).strip() if match else text
    if len(payload) > (MAX_UPLOAD_BYTES * 4) // 3 + 1024:
        return None, "图片体积超过 20 MiB 上限，请压缩后再上传。"
    try:
        decoded = base64.b64decode(payload, validate=True)
    except (binascii.Error, ValueError):
        return None, "image_base64 不是合法的 Base64 编码；建议改用 create_upload_link 上传原图。"
    if not decoded:
        return None, "解码后的图片内容为空。"
    if len(decoded) > MAX_UPLOAD_BYTES:
        return None, "图片体积超过 20 MiB 上限，请压缩后再上传。"
    return decoded, ""


_BLOCKED_IPV6_NETS: tuple[ipaddress.IPv6Network, ...] = (
    ipaddress.IPv6Network("64:ff9b::/96"),
    ipaddress.IPv6Network("64:ff9b:1::/48"),
    ipaddress.IPv6Network("2002::/16"),
    ipaddress.IPv6Network("2001::/32"),
)


def _is_global_ip(raw_ip: str) -> bool:
    try:
        addr = ipaddress.ip_address(raw_ip)
    except ValueError:
        return False
    if isinstance(addr, ipaddress.IPv6Address):
        if addr.ipv4_mapped is not None:
            addr = addr.ipv4_mapped
        elif any(addr in net for net in _BLOCKED_IPV6_NETS):
            return False
    return (
        addr.is_global
        and not addr.is_private
        and not addr.is_loopback
        and not addr.is_link_local
        and not addr.is_multicast
        and not addr.is_reserved
    )


async def _validate_public_https_url(url: str) -> str | None:
    """Validate that `url` is a safe public HTTPS target (returns error message or None)."""
    parts = urlsplit(url.strip())
    if parts.scheme.lower() != "https":
        return "image_url 仅允许公网 https:// 链接。"
    if parts.username or parts.password:
        return "image_url 不允许包含凭据信息。"
    if parts.port not in (None, 443):
        return "image_url 仅允许标准 443 端口。"
    host = (parts.hostname or "").strip().lower()
    if not host or host in {"localhost", "localhost.localdomain"} or host.endswith(".local"):
        return "拒绝访问本地或内网地址。"
    try:
        ipaddress.ip_address(host)
        if not _is_global_ip(host):
            return "拒绝访问内网、回环或保留 IP 地址。"
        return None
    except ValueError:
        pass
    port = parts.port or 443
    try:
        infos = await asyncio.to_thread(socket.getaddrinfo, host, port, type=socket.SOCK_STREAM)
    except OSError:
        return f"无法解析图片域名：{host}"
    if not infos:
        return f"无法解析图片域名：{host}"
    for info in infos:
        ip_str = str(info[4][0])
        if not _is_global_ip(ip_str):
            return "图片域名解析到内网或保留地址，已按安全策略拦截。"
    return None


async def _download_public_image(
    url: str,
    *,
    transport: httpx.AsyncBaseTransport | None = None,
) -> tuple[bytes | None, str, str]:
    """Download image bytes from a validated public HTTPS URL. Returns `(bytes, filename, err)`."""
    current = url.strip()
    timeout = httpx.Timeout(connect=5.0, read=_DOWNLOAD_TIMEOUT_S, write=5.0, pool=5.0)
    headers = {
        "Accept": "image/avif,image/webp,image/png,image/jpeg,image/*;q=0.8",
        "User-Agent": "SaudadeBlogAgent/1.0 (+https://saudade.site)",
    }
    async with httpx.AsyncClient(
        timeout=timeout,
        follow_redirects=False,
        transport=transport,
        trust_env=False,
    ) as http:
        for _hop in range(_MAX_DOWNLOAD_REDIRECTS + 1):
            err = await _validate_public_https_url(current)
            if err:
                return None, "", err
            try:
                async with http.stream("GET", current, headers=headers) as resp:
                    if resp.status_code in {301, 302, 303, 307, 308}:
                        loc = (resp.headers.get("location") or "").strip()
                        if not loc:
                            return None, "", "图片链接返回空重定向目标。"
                        current = urljoin(current, loc)
                        continue
                    if not resp.is_success:
                        return None, "", f"拉取远端图片失败（HTTP {resp.status_code}）。"
                    chunks: list[bytes] = []
                    total = 0
                    async for chunk in resp.aiter_bytes(65536):
                        total += len(chunk)
                        if total > MAX_UPLOAD_BYTES:
                            return None, "", "远端图片体积超过 20 MiB 上限，已中止下载。"
                        chunks.append(chunk)
                    raw = b"".join(chunks)
                    if not raw:
                        return None, "", "远端图片内容为空。"
                    name = PurePosixPath(urlsplit(current).path).name
                    return raw, name, ""
            except httpx.HTTPError as exc:
                return None, "", f"拉取远端图片失败：{type(exc).__name__}"
    return None, "", "图片链接重定向次数过多。"


def _sanitize_filename(raw_name: str, *, ext: str, display_name: str) -> str:
    candidate = raw_name.strip() or display_name.strip() or "mcp-upload"
    base = PurePosixPath(candidate.replace("\\", "/")).name
    stem = base.rsplit(".", 1)[0] if "." in base else base
    clean = _SAFE_STEM_RE.sub("-", stem).strip(".-")[:80] or "mcp-upload"
    return f"{clean}.{ext}"


def _format_public_url(raw_url: str) -> str:
    cleaned = raw_url.strip()
    if cleaned.startswith("/") and (settings.public_base_url or "").strip():
        return f"{settings.public_base_url.strip().rstrip('/')}{cleaned}"
    return cleaned


async def _apply_post_upload_actions(
    client: BlogV1Client,
    *,
    image_id: int,
    folder_id: int | None,
    display_name: str,
    description: str,
    favorite: bool,
    article_id: int | None,
    cover_fit: Literal["cover", "contain"],
    config: RunnableConfig | None,
) -> tuple[list[str], list[str]]:
    done: list[str] = []
    warnings: list[str] = []

    async def _post_action(tag: str, body: dict[str, Any], ok_msg: str) -> None:
        idem = make_idempotency_key(config, f"mcp-upload-{tag}", payload=body)
        res = await client.post(
            "/api/v1/admin/gallery/actions",
            json_body=body,
            config=config,
            idempotency_key=idem,
        )
        if res.ok:
            done.append(ok_msg)
        else:
            warnings.append(f"{ok_msg}失败：{res.error_message}")

    if folder_id is not None and folder_id > 0:
        await _post_action(
            "move",
            {"action": "move", "image_ids": [image_id], "folder_id": folder_id},
            f"归入目录 #{folder_id}",
        )
    if display_name.strip() or description.strip():
        meta_body: dict[str, Any] = {"action": "update_metadata", "image_id": image_id}
        if display_name.strip():
            meta_body["display_name"] = display_name.strip()[:120]
        if description.strip():
            meta_body["description"] = description.strip()[:500]
        await _post_action("meta", meta_body, "更新标题/简介")
    if favorite:
        await _post_action(
            "favorite",
            {"action": "favorite", "image_ids": [image_id], "is_favorite": True},
            "加入收藏",
        )
    if article_id is not None:
        await _post_action(
            "cover",
            {
                "action": "set_article_cover",
                "image_id": image_id,
                "article_id": article_id,
                "fit": cover_fit,
            },
            f"设为文章 #{article_id} 封面（{cover_fit}）",
        )
    return done, warnings


async def upload_binary_to_gallery(
    client: BlogV1Client,
    *,
    raw_bytes: bytes,
    filename: str,
    storage: Literal["local", "r2"],
    folder_id: int | None,
    display_name: str,
    description: str,
    favorite: bool,
    article_id: int | None,
    cover_fit: Literal["cover", "contain"],
    config: RunnableConfig | None,
) -> dict[str, Any]:
    """Validate binary bytes, upload multipart to Rust `/api/v1/admin/uploads`, and chain ops."""
    if not raw_bytes or len(raw_bytes) > MAX_UPLOAD_BYTES:
        return {"ok": False, "error": "图片内容为空或超过 20 MiB 上限。"}
    sniffed = sniff_image_format(raw_bytes)
    if sniffed is None:
        return {
            "ok": False,
            "error": (
                "不支持的文件内容：仅允许 PNG/JPEG/GIF/WebP/AVIF/BMP/ICO 真实图片，"
                "已拒绝 SVG 或非图片数据。"
            ),
        }
    ext, mime = sniffed
    safe_name = _sanitize_filename(filename, ext=ext, display_name=display_name)
    res = await client.post_multipart(
        "/api/v1/admin/uploads",
        files={"file": (safe_name, raw_bytes, mime)},
        data={"target": storage},
        config=config,
    )
    if not res.ok:
        return {"ok": False, "error": f"上传图片到图库失败：{res.error_message}"}

    raw_url = str(res.data or "").strip()
    full_url = _format_public_url(raw_url)
    meta = res.meta if isinstance(res.meta, dict) else {}
    image_id_raw = meta.get("image_id")
    image_id = int(image_id_raw) if isinstance(image_id_raw, int) and image_id_raw > 0 else None
    actual_storage = str(meta.get("storage") or storage)
    done: list[str] = []
    warnings: list[str] = []
    if image_id is not None:
        done, warnings = await _apply_post_upload_actions(
            client,
            image_id=image_id,
            folder_id=folder_id,
            display_name=display_name,
            description=description,
            favorite=favorite,
            article_id=article_id,
            cover_fit=cover_fit,
            config=config,
        )
    alt = display_name.strip() or safe_name
    return {
        "ok": True,
        "image_id": image_id,
        "filename": safe_name,
        "size_bytes": len(raw_bytes),
        "storage": actual_storage,
        "url": full_url,
        "markdown": f"![{alt}]({full_url})",
        "done": done,
        "warnings": warnings,
    }


def _format_upload_result(result: dict[str, Any]) -> str:
    if not result.get("ok"):
        return str(result.get("error") or "上传图片失败。")
    img_id = result.get("image_id")
    size_kib = float(result.get("size_bytes") or 0) / 1024.0
    lines = [
        "### 已上传图片至博客图库",
        f"- 图片编号：`#{img_id}`" if img_id else "- 图片编号：已入库（未返回编号）",
        f"- 文件名：`{result.get('filename')}`（{size_kib:.1f} KiB，"
        f"存储：`{result.get('storage')}`）",
        f"- 原始 URL：{result.get('url')}",
        f"- Markdown 引用：`{result.get('markdown')}`",
    ]
    done = result.get("done") or []
    warnings = result.get("warnings") or []
    if done:
        lines.append("- 已自动完成后续整理：" + "、".join(str(x) for x in done))
    if warnings:
        lines.append(
            "- 注意（图片已入库，但部分后续步骤未完成）：" + "；".join(str(x) for x in warnings)
        )
    return "\n".join(lines)


def _caller_uid(config: RunnableConfig | None) -> int:
    if config and isinstance(config.get("configurable"), dict):
        raw = config["configurable"].get("uid")
        if isinstance(raw, int) and raw > 0:
            return raw
    return settings.mcp_blog_admin_uid


async def _handle_create_upload_link(
    *,
    storage: Literal["local", "r2"],
    folder_id: int | None,
    display_name: str,
    description: str,
    favorite: bool,
    article_id: int | None,
    cover_fit: Literal["cover", "contain"],
    config: RunnableConfig | None,
) -> str:
    ticket = await create_upload_ticket(
        owner_uid=_caller_uid(config),
        storage=storage,
        folder_id=folder_id,
        display_name=display_name,
        description=description,
        favorite=favorite,
        article_id=article_id,
        cover_fit=cover_fit,
    )
    url = upload_ticket_url(ticket.ticket_id)
    preset = [f"存储={storage}"]
    if folder_id and folder_id > 0:
        preset.append(f"目录=#{folder_id}")
    if display_name.strip():
        preset.append(f"标题={display_name.strip()}")
    if article_id:
        preset.append(f"自动设为文章 #{article_id} 封面（{cover_fit}）")
    return (
        "### 已生成一次性安全上传链接（15 分钟有效，最高 20 MiB，无需 Base64）\n"
        f"- 上传链接：[点击打开上传页]({url})\n"
        f"- 完整地址：{url}\n"
        f"- 票据编号：`{ticket.ticket_id}`\n"
        f"- 预绑定动作：{'，'.join(preset)}\n"
        "- 使用方式：请将上方链接发给站长；站长点开后可直接 **Ctrl+V 粘贴剪贴板图片**、"
        "拖拽或从手机相册选图上传（亦支持 `curl -F file=@cover.png '<上传地址>'`）。\n"
        f"- 站长回复「传好了」后，调用 `ops_upload_gallery_image(action='check_ticket', "
        f"ticket_id='{ticket.ticket_id}')` 即可获取 `image_id` 与公网 URL。"
    )


async def _handle_check_ticket(ticket_id: str) -> str:
    tid = ticket_id.strip()
    if not tid:
        return "查询上传状态必须提供 `ticket_id`（例如 `upl_...`）。"
    ticket = await get_upload_ticket(tid)
    if ticket is None:
        return f"未找到上传票据 `{tid}`，可能已过期或编号有误。"
    if ticket.status == "completed" and ticket.result:
        return _format_upload_result(ticket.result)
    if time.time() > ticket.expires_at:
        return (
            f"上传票据 `{tid}` 已过期（未收到上传），"
            "请重新调用 `create_upload_link` 生成新链接。"
        )
    return f"上传票据 `{tid}` 仍在等待站长上传（链接仍有效），上传完成后再查询即可。"


async def _run_ops_upload_gallery_image(
    client: BlogV1Client,
    *,
    action: Literal["create_upload_link", "check_ticket", "upload"],
    ticket_id: str,
    image_base64: str,
    image_url: str,
    filename: str,
    storage: Literal["local", "r2"],
    folder_id: int | None,
    display_name: str,
    description: str,
    favorite: bool,
    article_id: int | None,
    cover_fit: Literal["cover", "contain"],
    config: RunnableConfig | None,
    download_transport: httpx.AsyncBaseTransport | None = None,
) -> str:
    has_b64 = bool(image_base64.strip())
    has_url = bool(image_url.strip())
    if action == "check_ticket" or (ticket_id.strip() and not has_b64 and not has_url):
        return await _handle_check_ticket(ticket_id)
    if action == "create_upload_link" and not has_b64 and not has_url:
        return await _handle_create_upload_link(
            storage=storage,
            folder_id=folder_id,
            display_name=display_name,
            description=description,
            favorite=favorite,
            article_id=article_id,
            cover_fit=cover_fit,
            config=config,
        )
    if not has_b64 and not has_url:
        return await _handle_create_upload_link(
            storage=storage,
            folder_id=folder_id,
            display_name=display_name,
            description=description,
            favorite=favorite,
            article_id=article_id,
            cover_fit=cover_fit,
            config=config,
        )
    if has_b64 and has_url:
        return (
            "请只提供 `image_url` 或 `image_base64` 其中一项"
            "（云端对话推荐使用 `create_upload_link`）。"
        )

    inferred_name = filename.strip()
    if has_url:
        raw_bytes, dl_name, err = await _download_public_image(
            image_url, transport=download_transport
        )
        if err or raw_bytes is None:
            return err
        if not inferred_name:
            inferred_name = dl_name
    else:
        raw_bytes, err = _decode_base64_image(image_base64)
        if err or raw_bytes is None:
            return err

    result = await upload_binary_to_gallery(
        client,
        raw_bytes=raw_bytes,
        filename=inferred_name,
        storage=storage,
        folder_id=folder_id,
        display_name=display_name,
        description=description,
        favorite=favorite,
        article_id=article_id,
        cover_fit=cover_fit,
        config=config,
    )
    return _format_upload_result(result)


def build_ops_upload_tool(client: BlogV1Client) -> BaseTool:
    """Build the MCP-only `ops_upload_gallery_image` tool for external clients like Gemini."""

    async def ops_upload_gallery_image(
        config: RunnableConfig,
        action: Literal["create_upload_link", "check_ticket", "upload"] = "create_upload_link",
        ticket_id: str = "",
        image_url: str = "",
        image_base64: str = "",
        filename: str = "",
        storage: Literal["local", "r2"] = "local",
        folder_id: int | None = None,
        display_name: str = "",
        description: str = "",
        favorite: bool = False,
        article_id: int | None = None,
        cover_fit: Literal["cover", "contain"] = "cover",
    ) -> str:
        return await _run_ops_upload_gallery_image(
            client,
            action=action,
            ticket_id=ticket_id,
            image_base64=image_base64,
            image_url=image_url,
            filename=filename,
            storage=storage,
            folder_id=folder_id,
            display_name=display_name,
            description=description,
            favorite=favorite,
            article_id=article_id,
            cover_fit=cover_fit,
            config=config,
        )

    return StructuredTool.from_function(
        coroutine=ops_upload_gallery_image,
        name="ops_upload_gallery_image",
        description=(
            "行业标准图库图片上传（无需 Base64）：默认 action='create_upload_link' 生成15分钟一次性"
            "预签名上传链接（支持拖拽/Ctrl+V粘贴/curl multipart，最高20MiB），"
            "预绑定存储(local/r2)、目录、标题与文章封面，传完用 action='check_ticket' 取回 URL；"
            "若已有公网 HTTPS 图链也可直接传 image_url 拉取入库。"
        ),
        args_schema=OpsUploadGalleryImageArgs,
    )
