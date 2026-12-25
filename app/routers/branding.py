"""Public branding asset/manifest endpoints and Owner-only Branding Settings UI."""
from __future__ import annotations

import mimetypes
from typing import Optional
from urllib.parse import quote

from fastapi import APIRouter, Depends, File, Form, HTTPException, Request, UploadFile, status
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse

from app.core.dependencies import (
    get_current_session,
    require_owner,
    require_permission,
    verify_csrf_token,
)
from app.core.templates import templates
from app.models.session import UserSession
from app.models.user import User
from app.services.branding_service import (
    BrandingValidationError,
    DEFAULT_APP_NAME_EN,
    DEFAULT_APP_NAME_FA,
    DEFAULT_ORG_NAME_EN,
    DEFAULT_ORG_NAME_FA,
    DEFAULT_PRIMARY_COLOR,
    DEFAULT_SECONDARY_COLOR,
    DEFAULT_SHORT_NAME,
    DEFAULT_TAGLINE_EN,
    DEFAULT_TAGLINE_FA,
    build_web_manifest,
    delete_branding_asset,
    get_branding_view,
    load_branding_config,
    reset_branding_config,
    resolve_public_asset_file,
    save_branding_asset,
    save_branding_config,
)

router = APIRouter(tags=["branding"])

_MIME_BY_EXT = {
    ".png": "image/png",
    ".ico": "image/x-icon",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".webp": "image/webp",
}


@router.get("/branding/assets/{filename}", include_in_schema=False)
def serve_branding_asset(filename: str, v: Optional[str] = None):
    """Serve validated, deployment-specific raster branding assets safely."""
    path = resolve_public_asset_file(filename)
    if path is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Branding asset not found")

    ext = path.suffix.lower()
    if ext not in _MIME_BY_EXT:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Unsupported asset format")

    media_type = _MIME_BY_EXT.get(ext) or mimetypes.guess_type(str(path))[0] or "application/octet-stream"
    cache_control = "public, max-age=31536000, immutable" if v else "no-cache"
    return FileResponse(
        path=str(path),
        media_type=media_type,
        headers={
            "X-Content-Type-Options": "nosniff",
            "Cache-Control": cache_control,
        },
    )


@router.get("/icons/site.webmanifest", include_in_schema=False)
def serve_dynamic_web_manifest():
    """Serve dynamic PWA manifest reflecting active deployment branding."""
    return JSONResponse(
        content=build_web_manifest(),
        media_type="application/manifest+json",
        headers={"Cache-Control": "public, max-age=86400, stale-while-revalidate=604800"},
    )


def _branding_defaults_dict() -> dict[str, str]:
    return {
        "org_name_fa": DEFAULT_ORG_NAME_FA,
        "org_name_en": DEFAULT_ORG_NAME_EN,
        "app_name_fa": DEFAULT_APP_NAME_FA,
        "app_name_en": DEFAULT_APP_NAME_EN,
        "short_name": DEFAULT_SHORT_NAME,
        "tagline_fa": DEFAULT_TAGLINE_FA,
        "tagline_en": DEFAULT_TAGLINE_EN,
        "primary_color": DEFAULT_PRIMARY_COLOR,
        "secondary_color": DEFAULT_SECONDARY_COLOR,
    }


@router.get(
    "/tutor/settings/branding",
    response_class=HTMLResponse,
    dependencies=[Depends(require_owner), Depends(require_permission("system.branding"))],
)
def get_branding_settings_page(
    request: Request,
    msg: Optional[str] = None,
    err: Optional[str] = None,
    current_user: User = Depends(require_owner),
    current_session: UserSession = Depends(get_current_session),
):
    cfg = load_branding_config()
    return templates.TemplateResponse(
        request=request,
        name="tutor/settings/branding.html",
        context={
            "branding_cfg": cfg,
            "branding_defaults": _branding_defaults_dict(),
            "msg": msg,
            "err": err,
            "current_user": current_user,
            "current_session": current_session,
        },
    )


@router.post(
    "/tutor/settings/branding",
    dependencies=[Depends(require_owner), Depends(require_permission("system.branding")), Depends(verify_csrf_token)],
)
async def post_save_branding_settings(
    org_name_fa: str = Form(""),
    org_name_en: str = Form(""),
    app_name_fa: str = Form(""),
    app_name_en: str = Form(""),
    short_name: str = Form(""),
    tagline_fa: str = Form(""),
    tagline_en: str = Form(""),
    login_headline_fa: str = Form(""),
    login_headline_en: str = Form(""),
    landing_subtitle_fa: str = Form(""),
    landing_subtitle_en: str = Form(""),
    copyright_holder_fa: str = Form(""),
    copyright_holder_en: str = Form(""),
    footer_text_fa: str = Form(""),
    footer_text_en: str = Form(""),
    primary_color: str = Form(DEFAULT_PRIMARY_COLOR),
    secondary_color: str = Form(DEFAULT_SECONDARY_COLOR),
    support_email: str = Form(""),
    support_phone: str = Form(""),
    website_url: str = Form(""),
    social_telegram: str = Form(""),
    social_instagram: str = Form(""),
    social_linkedin: str = Form(""),
    logo_light_file: Optional[UploadFile] = File(None),
    logo_dark_file: Optional[UploadFile] = File(None),
    pwa_icon_file: Optional[UploadFile] = File(None),
    favicon_file: Optional[UploadFile] = File(None),
):
    try:
        save_branding_config(
            {
                "org_name_fa": org_name_fa,
                "org_name_en": org_name_en,
                "app_name_fa": app_name_fa,
                "app_name_en": app_name_en,
                "short_name": short_name,
                "tagline_fa": tagline_fa,
                "tagline_en": tagline_en,
                "login_headline_fa": login_headline_fa,
                "login_headline_en": login_headline_en,
                "landing_subtitle_fa": landing_subtitle_fa,
                "landing_subtitle_en": landing_subtitle_en,
                "copyright_holder_fa": copyright_holder_fa,
                "copyright_holder_en": copyright_holder_en,
                "footer_text_fa": footer_text_fa,
                "footer_text_en": footer_text_en,
                "primary_color": primary_color,
                "secondary_color": secondary_color,
                "support_email": support_email,
                "support_phone": support_phone,
                "website_url": website_url,
                "social_telegram": social_telegram,
                "social_instagram": social_instagram,
                "social_linkedin": social_linkedin,
            }
        )

        uploads = (
            ("logo_light", logo_light_file),
            ("logo_dark", logo_dark_file),
            ("pwa_icon", pwa_icon_file),
            ("favicon", favicon_file),
        )
        for slot, upload in uploads:
            if upload is not None and upload.filename:
                data = await upload.read()
                if data:
                    save_branding_asset(
                        slot,
                        data,
                        filename=upload.filename,
                        content_type=upload.content_type or "",
                    )
    except BrandingValidationError as exc:
        return RedirectResponse(
            url=f"/tutor/settings/branding?err={quote(str(exc))}",
            status_code=status.HTTP_303_SEE_OTHER,
        )

    return RedirectResponse(
        url=f"/tutor/settings/branding?msg={quote('Branding settings saved successfully.')}",
        status_code=status.HTTP_303_SEE_OTHER,
    )


@router.post(
    "/tutor/settings/branding/delete-asset",
    dependencies=[Depends(require_owner), Depends(require_permission("system.branding")), Depends(verify_csrf_token)],
)
def post_delete_branding_asset(slot: str = Form(...)):
    try:
        delete_branding_asset(slot.strip())
    except BrandingValidationError as exc:
        return RedirectResponse(
            url=f"/tutor/settings/branding?err={quote(str(exc))}",
            status_code=status.HTTP_303_SEE_OTHER,
        )
    return RedirectResponse(
        url=f"/tutor/settings/branding?msg={quote('Branding asset removed.')}",
        status_code=status.HTTP_303_SEE_OTHER,
    )


@router.post(
    "/tutor/settings/branding/reset",
    dependencies=[Depends(require_owner), Depends(require_permission("system.branding")), Depends(verify_csrf_token)],
)
def post_reset_branding():
    reset_branding_config()
    return RedirectResponse(
        url=f"/tutor/settings/branding?msg={quote('Branding reset to Valhalla defaults.')}",
        status_code=status.HTTP_303_SEE_OTHER,
    )
