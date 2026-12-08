# -*- coding: utf-8 -*-
"""
对接 http://47.76.171.125:9001 (小红书数据管理平台) 与阿里云香港 OSS 直传客户端：
- POST /video/api/login 登录获取 token (Header: token)
- GET  /video/api/group/type/list 获取素材分组列表
- GET  /video/api/add/group/type?name=... 新建素材分组
- GET  /video/api/library/list 拉取平台现有图文素材（支持一键导入优化）
- GET  /video/api/get/os/list 获取临时 STS 凭证并签名 PUT 直传阿里云 OSS (qyxhsimg)
- POST /video/api/add/library 提交优化后的新增图文素材
"""

import base64
import email.utils
import hashlib
import hmac
import json
import mimetypes
from pathlib import Path
from typing import Any, Dict, List, Optional

import httpx

AUTH_EXPIRED_CODES = {401, 40001, 40002, 40003, 40004}


class XhsPlatformClient:
    def __init__(
        self,
        api_base: str = "http://47.76.171.125:9001",
        username: str = "777",
        password: str = "123456",
    ) -> None:
        self.api_base = api_base.rstrip("/")
        self.username = username
        self.password = password
        self._token: Optional[str] = None

    def update_credentials(self, api_base: str, username: str, password: str) -> None:
        new_base = (api_base or "http://47.76.171.125:9001").strip().rstrip("/")
        if (new_base, username, password) != (self.api_base, self.username, self.password):
            self.api_base = new_base
            self.username = username
            self.password = password
            self._token = None

    async def login(self) -> str:
        url = f"{self.api_base}/video/api/login"
        payload = {
            "username": self.username,
            "password": self.password,
        }
        async with httpx.AsyncClient(timeout=15.0) as client:
            resp = await client.post(
                url,
                json=payload,
                headers={"Content-Type": "application/json;charset=UTF-8"},
            )
            resp.raise_for_status()
            data = resp.json()

        if data.get("code") != 200:
            raise RuntimeError(f"平台登录失败: {data.get('msg') or data}")

        token = ((data.get("data") or {}).get("userinfo") or {}).get("token")
        if not token:
            raise RuntimeError("平台登录响应未包含 userinfo.token")
        self._token = str(token)
        return self._token

    async def _request(
        self,
        method: str,
        path: str,
        params: Optional[Dict[str, Any]] = None,
        json_body: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        if not self._token:
            await self.login()

        for attempt in range(2):
            headers: Dict[str, str] = {"token": self._token or ""}
            if json_body is not None:
                headers["Content-Type"] = "application/json;charset=UTF-8"

            async with httpx.AsyncClient(timeout=20.0) as client:
                resp = await client.request(
                    method=method,
                    url=f"{self.api_base}{path}",
                    params=params,
                    json=json_body,
                    headers=headers,
                )

            if resp.status_code == 401 and attempt == 0:
                await self.login()
                continue

            resp.raise_for_status()
            data = resp.json()
            code = data.get("code")
            if code in AUTH_EXPIRED_CODES and attempt == 0:
                await self.login()
                continue
            if code != 200:
                raise RuntimeError(f"平台接口 {path} 返回异常 (code={code}): {data.get('msg') or data}")
            return data

        raise RuntimeError(f"平台接口 {path} 鉴权失败")

    async def list_groups(self) -> List[Dict[str, Any]]:
        data = await self._request("GET", "/video/api/group/type/list")
        raw_list = data.get("data") or []
        return [{"id": item.get("id"), "name": item.get("name", "")} for item in raw_list if isinstance(item, dict)]

    async def create_group(self, name: str) -> Dict[str, Any]:
        clean_name = name.strip()
        if not clean_name:
            raise ValueError("分组名称不能为空")
        await self._request("GET", "/video/api/add/group/type", params={"name": clean_name})
        groups = await self.list_groups()
        matched = next((g for g in reversed(groups) if g["name"] == clean_name), None)
        return {"groups": groups, "created": matched or {"name": clean_name}}

    async def list_image_text_materials(
        self,
        material_group: int = -1,
        keyword: str = "",
        limit: int = 60,
    ) -> List[Dict[str, Any]]:
        params = {
            "is_recover": -1,
            "title": keyword.strip(),
            "group_id": 2,  # 2 = 图文素材
            "material_group": material_group,
            "fb_state": -1,
            "remark": "",
            "page": 1,
            "pageSize": 9999,
        }
        data = await self._request("GET", "/video/api/library/list", params=params)
        rows = (data.get("data") or {}).get("date") or []
        parsed_rows: List[Dict[str, Any]] = []

        for row in rows:
            if not isinstance(row, dict):
                continue
            if material_group not in (-1, None, "", "-1"):
                if str(row.get("material_group") or "") != str(material_group):
                    continue
            if keyword.strip():
                kw_low = keyword.strip().lower()
                t_str = f"{row.get('title') or ''} {row.get('content') or ''}".lower()
                if kw_low not in t_str:
                    continue
            raw_url = row.get("url") or ""
            urls: List[str] = []
            if isinstance(raw_url, list):
                urls = [str(u) for u in raw_url if u]
            elif isinstance(raw_url, str) and raw_url.strip():
                s = raw_url.strip()
                if s.startswith("["):
                    try:
                        urls = [str(u) for u in json.loads(s) if u]
                    except Exception:
                        urls = []
                else:
                    urls = [u.strip() for u in s.split(",") if u.strip()]

            raw_topic = row.get("topic") or ""
            topics: List[str] = []
            if isinstance(raw_topic, list):
                topics = [str(t).lstrip("#") for t in raw_topic if t]
            elif isinstance(raw_topic, str) and raw_topic.strip():
                ts = raw_topic.strip()
                if ts.startswith("["):
                    try:
                        topics = [str(t).lstrip("#") for t in json.loads(ts) if t]
                    except Exception:
                        topics = []
                else:
                    topics = [t.strip().lstrip("#") for t in ts.split(",") if t.strip()]

            parsed_rows.append({
                "id": row.get("id"),
                "material_group": row.get("material_group"),
                "material_group_name": row.get("material_group_name") or "",
                "title": row.get("title") or "",
                "content": row.get("content") or "",
                "urls": urls,
                "topics": topics,
                "mentions": row.get("mentions") or "",
                "remark": row.get("remark") or "",
                "fb_state": row.get("fb_state", 0),
                "create_time": row.get("create_time") or "",
            })
            if len(parsed_rows) >= limit:
                break

        return parsed_rows

    async def list_work_releases(
        self,
        page: int = 1,
        page_size: int = 80,
        status: str = "-1",
        keyword: str = "",
    ) -> Dict[str, Any]:
        """拉取『作品发布』(/video/api/release/list) 任务记录（含小红书笔记链接 zpurl 与原图 img）。"""
        params = {
            "title": keyword.strip(),
            "username_id": "",
            "status": str(status),
            "remark": "",
            "page": page,
            "page_size": page_size,
        }
        data = await self._request("GET", "/video/api/release/list", params=params)
        payload = data.get("data") or {}
        rows = payload.get("date") or []
        total = int(payload.get("count") or len(rows))

        parsed: List[Dict[str, Any]] = []
        for row in rows:
            if not isinstance(row, dict):
                continue
            raw_img = row.get("img") or row.get("url") or []
            imgs: List[str] = []
            if isinstance(raw_img, list):
                imgs = [str(u).strip() for u in raw_img if u and str(u).strip()]
            elif isinstance(raw_img, str) and raw_img.strip():
                s = raw_img.strip()
                if s.startswith("["):
                    try:
                        imgs = [str(u).strip() for u in json.loads(s) if u and str(u).strip()]
                    except Exception:
                        imgs = []
                else:
                    imgs = [u.strip() for u in s.split(",") if u.strip()]

            raw_topic = row.get("topic") or []
            topics: List[str] = []
            if isinstance(raw_topic, list):
                topics = [str(t).strip().lstrip("#") for t in raw_topic if t and str(t).strip()]
            elif isinstance(raw_topic, str) and raw_topic.strip():
                ts = raw_topic.strip()
                if ts.startswith("["):
                    try:
                        topics = [str(t).strip().lstrip("#") for t in json.loads(ts) if t and str(t).strip()]
                    except Exception:
                        topics = []
                else:
                    topics = [t.strip().lstrip("#") for t in ts.split(",") if t.strip()]

            parsed.append({
                "id": row.get("id"),
                "username": row.get("username") or "",
                "redid": row.get("redid") or "",
                "title": (row.get("name") or row.get("title") or "").strip(),
                "content": (row.get("content") or "").strip(),
                "topics": topics,
                "urls": imgs,
                "zpurl": (row.get("zpurl") or "").strip(),
                "status": str(row.get("status") if row.get("status") is not None else ""),
                "remark": (row.get("remark") or "").strip(),
                "mentions": (row.get("mentions") or "").strip(),
                "create_time": (row.get("create_time") or "").strip(),
            })

        return {"total": total, "rows": parsed}

    async def get_oss_sts(self) -> Dict[str, str]:
        data = await self._request("GET", "/video/api/get/os/list")
        oss_cfg = data.get("data") or {}
        required = ["region", "accessKeyId", "accessKeySecret", "bucket"]
        for k in required:
            if not oss_cfg.get(k):
                raise RuntimeError(f"平台返回 OSS 凭证缺少字段: {k}")
        return oss_cfg

    async def upload_file_to_oss(
        self,
        file_path: str,
        oss_cfg: Optional[Dict[str, str]] = None,
    ) -> str:
        """使用 STS 临时凭证计算 Aliyun OSS V1 HMAC-SHA1 签名直传图片并返回公网 HTTPS URL。"""
        cfg = oss_cfg or await self.get_oss_sts()
        p = Path(file_path)
        file_bytes = p.read_bytes()
        if len(file_bytes) > 3 * 1024 * 1024:
            raise ValueError(f"图片 {p.name} 超过平台 3MB 限制 ({len(file_bytes)} bytes)")

        md5_hex = hashlib.md5(file_bytes).hexdigest()
        ext = p.suffix.lower()
        if ext not in (".jpg", ".jpeg", ".png"):
            ext = ".jpg"
        if ext == ".jpeg":
            ext = ".jpg"

        object_key = f"{md5_hex}{ext}"
        content_type = mimetypes.guess_type(object_key)[0] or "image/jpeg"

        region = str(cfg["region"]).strip()
        bucket = str(cfg["bucket"]).strip()
        ak = str(cfg["accessKeyId"]).strip()
        sk = str(cfg["accessKeySecret"]).strip()
        sts_token = str(cfg.get("securityToken") or "").strip()

        if region.startswith("http://") or region.startswith("https://"):
            clean_host = region.split("://", 1)[1].rstrip("/")
        elif region.endswith(".aliyuncs.com"):
            clean_host = region
        else:
            clean_host = f"{region}.aliyuncs.com"

        if not clean_host.startswith(f"{bucket}."):
            endpoint_host = f"{bucket}.{clean_host}"
        else:
            endpoint_host = clean_host

        gmt_date = email.utils.formatdate(usegmt=True)
        canonical_oss_headers = f"x-oss-security-token:{sts_token}\n" if sts_token else ""
        canonical_resource = f"/{bucket}/{object_key}"
        string_to_sign = f"PUT\n\n{content_type}\n{gmt_date}\n{canonical_oss_headers}{canonical_resource}"

        sig = base64.b64encode(
            hmac.new(sk.encode("utf-8"), string_to_sign.encode("utf-8"), hashlib.sha1).digest()
        ).decode("utf-8")

        headers = {
            "Date": gmt_date,
            "Content-Type": content_type,
            "Authorization": f"OSS {ak}:{sig}",
        }
        if sts_token:
            headers["x-oss-security-token"] = sts_token

        put_url = f"https://{endpoint_host}/{object_key}"
        async with httpx.AsyncClient(timeout=35.0) as client:
            resp = await client.put(put_url, content=file_bytes, headers=headers)
            if resp.status_code not in (200, 201):
                raise RuntimeError(f"OSS 上传失败 (HTTP {resp.status_code}): {resp.text[:300]}")

        return put_url

    async def publish_image_text_material(
        self,
        title: str,
        content: str,
        topics: List[str],
        local_image_paths: List[str],
        material_group: Optional[int] = None,
        hs_state: str = "0",
        remark: str = "",
        mentions: str = "",
    ) -> Dict[str, Any]:
        """将处理好的防封图片批量上传至 OSS，并调用 /video/api/add/library 创建图文素材。"""
        if not title.strip():
            raise ValueError("标题不能为空")
        if len(title.strip()) > 20:
            raise ValueError(f"标题不能超过 20 个字（当前 {len(title.strip())} 字）")
        if not content.strip():
            raise ValueError("正文内容不能为空")
        if len(content.strip()) > 500:
            raise ValueError(f"正文不能超过 500 个字（当前 {len(content.strip())} 字）")
        if not local_image_paths:
            raise ValueError("新增图文至少需要上传 1 张图片")
        if len(local_image_paths) > 8:
            raise ValueError("平台单条图文最多支持 8 张图片")

        oss_cfg = await self.get_oss_sts()
        oss_urls: List[str] = []
        for img_path in local_image_paths:
            url = await self.upload_file_to_oss(img_path, oss_cfg=oss_cfg)
            oss_urls.append(url)

        clean_topics = [t.strip().lstrip("#") for t in topics if t and t.strip().lstrip("#")]

        body: Dict[str, Any] = {
            "group_id": 2,
            "title": title.strip(),
            "content": content.strip(),
            "url": json.dumps(oss_urls, ensure_ascii=False),
            "HsState": str(hs_state if hs_state in ("0", "1") else "0"),
            "remark": remark.strip(),
        }
        if material_group not in (None, "", -1, "-1", 0, "0"):
            body["material_group"] = int(material_group)
        if clean_topics:
            body["topic"] = json.dumps(clean_topics, ensure_ascii=False)
        if mentions and mentions.strip():
            body["mentions"] = mentions.strip()

        api_res = await self._request("POST", "/video/api/add/library", json_body=body)
        return {
            "ok": True,
            "oss_urls": oss_urls,
            "submitted_payload": body,
            "platform_response": api_res,
        }
