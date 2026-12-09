from __future__ import annotations

import asyncio
import time

import app.state

_osu_api_v2_token_lock = asyncio.Lock()


async def get_osu_api_v2_access_token(
    *,
    client_id: str,
    client_secret: str,
) -> str:
    if (
        app.state.cache.osu_api_v2_access_token is not None
        and time.monotonic() < app.state.cache.osu_api_v2_token_expires_at
    ):
        return app.state.cache.osu_api_v2_access_token

    async with _osu_api_v2_token_lock:
        if (
            app.state.cache.osu_api_v2_access_token is not None
            and time.monotonic() < app.state.cache.osu_api_v2_token_expires_at
        ):
            return app.state.cache.osu_api_v2_access_token

        response = await app.state.services.http_client.post(
            "https://osu.ppy.sh/oauth/token",
            json={
                "client_id": int(client_id),
                "client_secret": client_secret,
                "grant_type": "client_credentials",
                "scope": "public",
            },
            timeout=5.0,
        )
        response.raise_for_status()
        payload = response.json()
        if not isinstance(payload, dict):
            raise ValueError("osu! OAuth returned an invalid token response.")

        access_token = payload.get("access_token")
        expires_in = payload.get("expires_in")
        if (
            not isinstance(access_token, str)
            or not access_token
            or not isinstance(expires_in, int | float)
        ):
            raise ValueError("osu! OAuth returned an invalid token response.")

        app.state.cache.osu_api_v2_access_token = access_token
        app.state.cache.osu_api_v2_token_expires_at = time.monotonic() + max(
            1.0,
            expires_in - 60,
        )
        return access_token


async def invalidate_osu_api_v2_access_token(token: str) -> None:
    async with _osu_api_v2_token_lock:
        if app.state.cache.osu_api_v2_access_token == token:
            app.state.cache.osu_api_v2_access_token = None
            app.state.cache.osu_api_v2_token_expires_at = 0.0
