"""Testes unitários para o cliente da Canva Connect API."""

from __future__ import annotations

import base64
import hashlib
import urllib.parse
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock

import pytest

from src.canva_client import (
    CANVA_API_BASE_URL,
    CanvaAuthError,
    CanvaClient,
    CanvaExportError,
    CanvaTimeoutError,
    build_authorization_url,
    exchange_authorization_code,
    generate_pkce_pair,
    persist_refresh_token_to_env,
)


def _mock_response(
    *,
    status_code: int = 200,
    json_data: dict[str, Any] | None = None,
    content_chunks: list[bytes] | None = None,
    text: str = "",
) -> MagicMock:
    resp = MagicMock()
    resp.status_code = status_code
    resp.ok = 200 <= status_code < 300
    resp.text = text
    if json_data is not None:
        resp.json.return_value = json_data
    else:
        resp.json.side_effect = ValueError("No JSON body")
    if content_chunks is not None:
        resp.iter_content.return_value = iter(content_chunks)
    return resp


class TestPkceAndEnvPersistence:
    def test_generate_pkce_pair_matches_rfc7636(self) -> None:
        verifier, challenge = generate_pkce_pair()
        assert 43 <= len(verifier) <= 128
        assert "=" not in verifier
        assert "=" not in challenge

        expected = (
            base64.urlsafe_b64encode(hashlib.sha256(verifier.encode("ascii")).digest())
            .decode("ascii")
            .rstrip("=")
        )
        assert challenge == expected

    def test_build_authorization_url_contains_required_params(self) -> None:
        url = build_authorization_url(
            client_id="cid-123",
            redirect_uri="http://127.0.0.1:8765/oauth/callback",
            code_challenge="chal-xyz",
            state="state-999",
        )
        parsed = urllib.parse.urlparse(url)
        query = urllib.parse.parse_qs(parsed.query)
        assert parsed.scheme == "https"
        assert parsed.netloc == "www.canva.com"
        assert query["code_challenge_method"] == ["s256"]
        assert query["response_type"] == ["code"]
        assert query["client_id"] == ["cid-123"]
        assert query["redirect_uri"] == ["http://127.0.0.1:8765/oauth/callback"]
        assert query["code_challenge"] == ["chal-xyz"]
        assert query["state"] == ["state-999"]
        assert "design:content:read" in query["scope"][0]
        assert "design:meta:read" in query["scope"][0]

    def test_persist_refresh_token_creates_updates_and_appends(
        self, tmp_path: Path
    ) -> None:
        env_file = tmp_path / ".env"

        # 1. Cria quando não existe
        persist_refresh_token_to_env(env_file, "tok-1")
        assert env_file.read_text(encoding="utf-8") == "CANVA_REFRESH_TOKEN=tok-1\n"

        # 2. Atualiza preservando outras chaves
        env_file.write_text(
            "CANVA_CLIENT_ID=abc\nCANVA_REFRESH_TOKEN=tok-1\nCANVA_DESIGN_ID=def\n",
            encoding="utf-8",
        )
        persist_refresh_token_to_env(env_file, "tok-2")
        assert (
            env_file.read_text(encoding="utf-8")
            == "CANVA_CLIENT_ID=abc\nCANVA_REFRESH_TOKEN=tok-2\nCANVA_DESIGN_ID=def\n"
        )

        # 3. Adiciona quando a chave não existe ainda
        env_file.write_text("CANVA_CLIENT_ID=abc\n", encoding="utf-8")
        persist_refresh_token_to_env(env_file, "tok-3")
        assert (
            env_file.read_text(encoding="utf-8")
            == "CANVA_CLIENT_ID=abc\nCANVA_REFRESH_TOKEN=tok-3\n"
        )


class TestCanvaOAuth:
    def test_missing_credentials_raises_auth_error(self) -> None:
        with pytest.raises(CanvaAuthError, match="incompletas"):
            CanvaClient(client_id="id", client_secret="", refresh_token="rt")

    def test_refresh_access_token_uses_basic_auth_and_rotates_token(self) -> None:
        session = MagicMock()
        session.post.return_value = _mock_response(
            json_data={
                "access_token": "acc-new",
                "refresh_token": "ref-rotated",
                "expires_in": 14400,
                "scope": "design:content:read design:meta:read",
            }
        )
        persisted: list[str] = []

        client = CanvaClient(
            client_id="my-id",
            client_secret="my-secret",
            refresh_token="ref-initial",
            session=session,
            on_token_refresh=persisted.append,
        )
        pair = client.refresh_access_token()

        assert pair.access_token == "acc-new"
        assert pair.refresh_token == "ref-rotated"
        assert client.refresh_token == "ref-rotated"
        assert persisted == ["ref-rotated"]

        call_args = session.post.call_args
        assert call_args.args[0] == f"{CANVA_API_BASE_URL}/oauth/token"
        expected_basic = base64.b64encode(b"my-id:my-secret").decode("ascii")
        assert call_args.kwargs["headers"]["Authorization"] == f"Basic {expected_basic}"
        assert call_args.kwargs["data"] == {
            "grant_type": "refresh_token",
            "refresh_token": "ref-initial",
        }

    def test_refresh_access_token_invalid_grant_raises(self) -> None:
        session = MagicMock()
        session.post.return_value = _mock_response(
            status_code=400,
            json_data={"error": "invalid_grant", "error_description": "Token reused"},
        )
        client = CanvaClient(
            client_id="id",
            client_secret="sec",
            refresh_token="stale",
            session=session,
        )
        with pytest.raises(CanvaAuthError, match="invalid_grant"):
            client.refresh_access_token()

    def test_exchange_authorization_code_success(self) -> None:
        session = MagicMock()
        session.post.return_value = _mock_response(
            json_data={"access_token": "acc-1", "refresh_token": "ref-1"}
        )
        pair = exchange_authorization_code(
            client_id="cid",
            client_secret="csec",
            code="auth-code",
            code_verifier="verif",
            redirect_uri="http://127.0.0.1:8765/oauth/callback",
            session=session,
        )
        assert pair.access_token == "acc-1"
        assert pair.refresh_token == "ref-1"


class TestCanvaExportFlow:
    def test_export_bulletin_pages_polls_and_downloads_kr_and_pt(
        self, tmp_path: Path
    ) -> None:
        session = MagicMock()

        # POST 1: refresh token; POST 2: export KR (pág 2); POST 3: export PT (pág 1)
        session.post.side_effect = [
            _mock_response(
                json_data={"access_token": "acc-ok", "refresh_token": "ref-2"}
            ),
            _mock_response(
                json_data={"job": {"id": "job-kr", "status": "in_progress"}}
            ),
            _mock_response(
                json_data={"job": {"id": "job-pt", "status": "in_progress"}}
            ),
        ]

        # GET: polling job-kr (in_progress -> success), job-pt (success), downloads
        session.get.side_effect = [
            _mock_response(json_data={"job": {"id": "job-kr", "status": "in_progress"}}),
            _mock_response(
                json_data={
                    "job": {
                        "id": "job-kr",
                        "status": "success",
                        "urls": ["https://export-download.canva.com/kr.png"],
                    }
                }
            ),
            _mock_response(
                json_data={
                    "job": {
                        "id": "job-pt",
                        "status": "success",
                        "urls": ["https://export-download.canva.com/pt.png"],
                    }
                }
            ),
            _mock_response(content_chunks=[b"\x89PNG", b"-KR-DATA"]),
            _mock_response(content_chunks=[b"\x89PNG", b"-PT-DATA"]),
        ]

        sleeps: list[float] = []
        client = CanvaClient(
            client_id="cid",
            client_secret="csec",
            refresh_token="ref-1",
            session=session,
            sleep_fn=sleeps.append,
        )

        exported = client.export_bulletin_pages(
            design_id="DAF_TEST_123",
            output_dir=tmp_path,
            page_kr=2,
            page_pt=1,
            export_quality="regular",
            width=5000,
            poll_interval=0.5,
        )

        assert exported.kr_path == tmp_path / "kr.png"
        assert exported.pt_path == tmp_path / "pt.png"
        assert exported.kr_path.read_bytes() == b"\x89PNG-KR-DATA"
        assert exported.pt_path.read_bytes() == b"\x89PNG-PT-DATA"
        assert sleeps == [0.5]

        # Confere payload enviado para cada página
        kr_post_json = session.post.call_args_list[1].kwargs["json"]
        pt_post_json = session.post.call_args_list[2].kwargs["json"]
        assert kr_post_json == {
            "design_id": "DAF_TEST_123",
            "format": {
                "type": "png",
                "export_quality": "regular",
                "pages": [2],
                "lossless": True,
                "width": 5000,
            },
        }
        assert pt_post_json["format"]["pages"] == [1]

    def test_wait_for_export_raises_on_failed_job(self) -> None:
        session = MagicMock()
        session.post.return_value = _mock_response(json_data={"access_token": "acc"})
        session.get.return_value = _mock_response(
            json_data={
                "job": {
                    "id": "job-err",
                    "status": "failed",
                    "error": {"code": "license_required", "message": "Pro element"},
                }
            }
        )
        client = CanvaClient("cid", "csec", "ref", session=session)
        with pytest.raises(CanvaExportError, match="license_required"):
            client.wait_for_export("job-err")

    def test_wait_for_export_raises_on_timeout(self) -> None:
        session = MagicMock()
        session.post.return_value = _mock_response(json_data={"access_token": "acc"})
        session.get.return_value = _mock_response(
            json_data={"job": {"id": "job-slow", "status": "in_progress"}}
        )
        clock = iter([0.0, 5.0, 11.0])
        client = CanvaClient(
            "cid",
            "csec",
            "ref",
            session=session,
            sleep_fn=lambda _: None,
            monotonic_fn=lambda: next(clock),
        )
        with pytest.raises(CanvaTimeoutError, match="Timeout"):
            client.wait_for_export("job-slow", poll_interval=1.0, timeout=10.0)

    def test_download_file_cleans_part_file_on_stream_error(
        self, tmp_path: Path
    ) -> None:
        session = MagicMock()
        resp = _mock_response(status_code=200)

        def _broken_stream(chunk_size: int = 65536):
            yield b"partial"
            raise ConnectionError("Conexão interrompida")

        resp.iter_content.side_effect = _broken_stream
        session.get.return_value = resp

        client = CanvaClient("cid", "csec", "ref", session=session)
        target = tmp_path / "kr.png"
        with pytest.raises(ConnectionError):
            client.download_file("https://export-download.canva.com/kr.png", target)

        assert not target.exists()
        assert not target.with_suffix(".png.part").exists()
