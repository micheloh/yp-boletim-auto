"""Cliente da Canva Connect API (OAuth2 PKCE/Refresh Token e exportação de páginas em PNG)."""

from __future__ import annotations

import argparse
import base64
import hashlib
import http.server
import logging
import os
import secrets
import time
import urllib.parse
import webbrowser
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

import requests

from src.config import Settings, update_secret

logger = logging.getLogger(__name__)

CANVA_API_BASE_URL = "https://api.canva.com/rest/v1"
CANVA_OAUTH_AUTHORIZE_URL = "https://www.canva.com/api/oauth/authorize"
CANVA_OAUTH_TOKEN_URL = f"{CANVA_API_BASE_URL}/oauth/token"

DEFAULT_OAUTH_SCOPES: tuple[str, ...] = (
    "design:content:read",
    "design:meta:read",
)
DEFAULT_REDIRECT_HOST = "127.0.0.1"
DEFAULT_REDIRECT_PORT = 8765
DEFAULT_REDIRECT_PATH = "/oauth/callback"


class CanvaError(RuntimeError):
    """Erro genérico nas chamadas à Canva Connect API."""


class CanvaAuthError(CanvaError):
    """Erro de autenticação ou renovação de token OAuth2 no Canva."""


class CanvaExportError(CanvaError):
    """Erro ao criar, consultar ou baixar um job de exportação do Canva."""


class CanvaTimeoutError(CanvaExportError):
    """Timeout atingido ao aguardar a conclusão do job de exportação no Canva."""


@dataclass(frozen=True)
class TokenPair:
    """Par de tokens retornado pelo endpoint OAuth2 do Canva."""

    access_token: str
    refresh_token: str | None = None
    expires_in: int | None = None
    scope: str = ""


@dataclass(frozen=True)
class ExportedPages:
    """Caminhos locais das páginas exportadas do boletim."""

    kr_path: Path
    pt_path: Path


def _encode_basic_auth(client_id: str, client_secret: str) -> str:
    raw = f"{client_id}:{client_secret}".encode("utf-8")
    return f"Basic {base64.b64encode(raw).decode('ascii')}"


def generate_pkce_pair() -> tuple[str, str]:
    """Gera ``(code_verifier, code_challenge)`` S256 conforme RFC 7636."""
    verifier = base64.urlsafe_b64encode(secrets.token_bytes(64)).decode("ascii").rstrip("=")
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    challenge = base64.urlsafe_b64encode(digest).decode("ascii").rstrip("=")
    return verifier, challenge


def build_authorization_url(
    client_id: str,
    redirect_uri: str,
    code_challenge: str,
    state: str,
    scopes: tuple[str, ...] = DEFAULT_OAUTH_SCOPES,
) -> str:
    """Monta a URL de autorização OAuth 2.0 + PKCE do Canva."""
    params = {
        "code_challenge_method": "s256",
        "response_type": "code",
        "client_id": client_id,
        "redirect_uri": redirect_uri,
        "scope": " ".join(scopes),
        "code_challenge": code_challenge,
        "state": state,
    }
    return f"{CANVA_OAUTH_AUTHORIZE_URL}?{urllib.parse.urlencode(params)}"


def persist_refresh_token_to_env(env_path: Path, new_refresh_token: str) -> None:
    """Atualiza (ou adiciona) ``CANVA_REFRESH_TOKEN`` em um arquivo ``.env`` local."""
    key = "CANVA_REFRESH_TOKEN"
    new_line = f"{key}={new_refresh_token}"

    if not env_path.exists():
        env_path.write_text(f"{new_line}\n", encoding="utf-8")
        return

    lines = env_path.read_text(encoding="utf-8").splitlines()
    updated = False
    for idx, line in enumerate(lines):
        stripped = line.strip()
        if stripped.startswith(f"{key}=") or stripped == key:
            lines[idx] = new_line
            updated = True
            break

    if not updated:
        lines.append(new_line)

    env_path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def build_token_persister(
    settings: Settings,
    env_path: Path | None = None,
) -> Callable[[str], None] | None:
    """Cria callback de persistência para a rotação obrigatória de ``CANVA_REFRESH_TOKEN``.

    O Canva invalida o ``refresh_token`` anterior a cada renovação.
    - Em Cloud Run (quando ``CLOUD_RUN_JOB`` ou ``K_SERVICE`` estiver presente e ``GCP_PROJECT_ID``
      estiver configurado), grava uma nova versão no Google Cloud Secret Manager.
    - Em execução local, se o arquivo ``.env`` existir, atualiza ``CANVA_REFRESH_TOKEN`` nele.
    """
    is_cloud_run = bool(os.getenv("CLOUD_RUN_JOB") or os.getenv("K_SERVICE"))
    if (
        is_cloud_run
        and settings.gcp_project_id
        and settings.gcp_project_id != "seu-projeto-gcp"
    ):

        def _persist_secret(new_token: str) -> None:
            logger.info("Persistindo novo CANVA_REFRESH_TOKEN no GCP Secret Manager.")
            update_secret(
                secret_name="CANVA_REFRESH_TOKEN",
                secret_value=new_token,
                project_id=settings.gcp_project_id,
            )

        return _persist_secret

    resolved_env = env_path or Path(".env")
    if resolved_env.is_file():

        def _persist_env(new_token: str) -> None:
            logger.info(
                "Persistindo novo CANVA_REFRESH_TOKEN rotacionado em %s.", resolved_env
            )
            persist_refresh_token_to_env(resolved_env, new_token)

        return _persist_env

    return None


def _extract_error_detail(response: requests.Response) -> str:
    try:
        data = response.json()
        if isinstance(data, dict):
            code = data.get("code") or data.get("error") or ""
            msg = data.get("message") or data.get("error_description") or ""
            detail = " - ".join(part for part in (str(code), str(msg)) if part)
            if detail:
                return detail
    except ValueError:
        pass
    return (response.text or "").strip()[:300] or f"HTTP {response.status_code}"


def exchange_authorization_code(
    client_id: str,
    client_secret: str,
    code: str,
    code_verifier: str,
    redirect_uri: str,
    session: requests.Session | None = None,
    timeout: float = 30.0,
) -> TokenPair:
    """Troca o ``authorization_code`` + ``code_verifier`` por ``access_token`` e ``refresh_token``."""
    http_session = session or requests.Session()
    response = http_session.post(
        CANVA_OAUTH_TOKEN_URL,
        headers={
            "Authorization": _encode_basic_auth(client_id, client_secret),
            "Content-Type": "application/x-www-form-urlencoded",
        },
        data={
            "grant_type": "authorization_code",
            "code": code,
            "code_verifier": code_verifier,
            "redirect_uri": redirect_uri,
        },
        timeout=timeout,
    )
    if not response.ok:
        raise CanvaAuthError(
            f"Falha ao trocar authorization_code ({response.status_code}): "
            f"{_extract_error_detail(response)}"
        )

    payload = response.json()
    access_token = payload.get("access_token")
    if not access_token:
        raise CanvaAuthError("Resposta OAuth do Canva não contém access_token.")

    return TokenPair(
        access_token=access_token,
        refresh_token=payload.get("refresh_token"),
        expires_in=payload.get("expires_in"),
        scope=payload.get("scope", ""),
    )


class CanvaClient:
    """Cliente autenticado para exportar páginas de um design via Canva Connect API."""

    def __init__(
        self,
        client_id: str,
        client_secret: str,
        refresh_token: str,
        *,
        base_url: str = CANVA_API_BASE_URL,
        session: requests.Session | None = None,
        on_token_refresh: Callable[[str], None] | None = None,
        request_timeout: float = 30.0,
        sleep_fn: Callable[[float], None] = time.sleep,
        monotonic_fn: Callable[[], float] = time.monotonic,
    ) -> None:
        if not client_id or not client_secret or not refresh_token:
            raise CanvaAuthError(
                "Credenciais do Canva incompletas: defina CANVA_CLIENT_ID, "
                "CANVA_CLIENT_SECRET e CANVA_REFRESH_TOKEN."
            )

        self.client_id = client_id
        self.client_secret = client_secret
        self.refresh_token = refresh_token
        self.base_url = base_url.rstrip("/")
        self._session = session or requests.Session()
        self._on_token_refresh = on_token_refresh
        self._request_timeout = request_timeout
        self._sleep = sleep_fn
        self._monotonic = monotonic_fn
        self._access_token: str | None = None

    @classmethod
    def from_settings(
        cls,
        settings: Settings,
        *,
        env_path: Path | None = None,
        on_token_refresh: Callable[[str], None] | None = None,
    ) -> "CanvaClient":
        persister = (
            on_token_refresh
            if on_token_refresh is not None
            else build_token_persister(settings, env_path=env_path)
        )
        return cls(
            client_id=settings.canva_client_id,
            client_secret=settings.canva_client_secret,
            refresh_token=settings.canva_refresh_token,
            on_token_refresh=persister,
        )

    def refresh_access_token(self) -> TokenPair:
        """Renova o ``access_token`` via ``refresh_token`` e persiste o novo ``refresh_token``."""
        logger.info("Renovando access_token da Canva Connect API.")
        response = self._session.post(
            f"{self.base_url}/oauth/token",
            headers={
                "Authorization": _encode_basic_auth(self.client_id, self.client_secret),
                "Content-Type": "application/x-www-form-urlencoded",
            },
            data={
                "grant_type": "refresh_token",
                "refresh_token": self.refresh_token,
            },
            timeout=self._request_timeout,
        )
        if not response.ok:
            raise CanvaAuthError(
                f"Falha ao renovar token do Canva ({response.status_code}): "
                f"{_extract_error_detail(response)}"
            )

        payload = response.json()
        access_token = payload.get("access_token")
        if not access_token:
            raise CanvaAuthError("Resposta de refresh do Canva não contém access_token.")

        self._access_token = access_token
        new_refresh_token = payload.get("refresh_token")
        if new_refresh_token and new_refresh_token != self.refresh_token:
            self.refresh_token = new_refresh_token
            if self._on_token_refresh is not None:
                self._on_token_refresh(new_refresh_token)
            else:
                logger.warning(
                    "Canva emitiu um novo refresh_token, mas nenhum handler de persistência "
                    "foi configurado. Atualize CANVA_REFRESH_TOKEN antes da próxima execução."
                )

        return TokenPair(
            access_token=access_token,
            refresh_token=new_refresh_token,
            expires_in=payload.get("expires_in"),
            scope=payload.get("scope", ""),
        )

    def _auth_headers(self) -> dict[str, str]:
        if not self._access_token:
            self.refresh_access_token()
        return {
            "Authorization": f"Bearer {self._access_token}",
            "Content-Type": "application/json",
        }

    def create_export_job(
        self,
        design_id: str,
        page: int,
        *,
        export_quality: str = "regular",
        width: int | None = None,
        lossless: bool = True,
    ) -> str:
        """Dispara um job assíncrono de exportação PNG para uma página específica."""
        if not design_id:
            raise CanvaExportError("CANVA_DESIGN_ID não informado.")
        if page < 1:
            raise ValueError(f"Número de página inválido (deve ser >= 1): {page}")

        format_spec: dict[str, Any] = {
            "type": "png",
            "export_quality": export_quality,
            "pages": [page],
            "lossless": lossless,
        }
        if width is not None:
            format_spec["width"] = width

        payload = {
            "design_id": design_id,
            "format": format_spec,
        }

        logger.info(
            "Iniciando exportação PNG no Canva (design=%s, página=%d, quality=%s).",
            design_id,
            page,
            export_quality,
        )
        response = self._session.post(
            f"{self.base_url}/exports",
            headers=self._auth_headers(),
            json=payload,
            timeout=self._request_timeout,
        )
        if not response.ok:
            raise CanvaExportError(
                f"Falha ao criar export job para página {page} "
                f"({response.status_code}): {_extract_error_detail(response)}"
            )

        data = response.json()
        job = data.get("job") or {}
        job_id = job.get("id")
        if not job_id:
            raise CanvaExportError(
                f"Resposta inesperada ao criar export job da página {page}: {data}"
            )
        return str(job_id)

    def get_export_job(self, export_id: str) -> dict[str, Any]:
        """Consulta o status atual de um job de exportação."""
        response = self._session.get(
            f"{self.base_url}/exports/{export_id}",
            headers=self._auth_headers(),
            timeout=self._request_timeout,
        )
        if not response.ok:
            raise CanvaExportError(
                f"Falha ao consultar export job '{export_id}' "
                f"({response.status_code}): {_extract_error_detail(response)}"
            )

        data = response.json()
        job = data.get("job")
        if not isinstance(job, dict):
            raise CanvaExportError(
                f"Resposta inesperada ao consultar export job '{export_id}': {data}"
            )
        return job

    def wait_for_export(
        self,
        export_id: str,
        *,
        poll_interval: float = 2.0,
        timeout: float = 180.0,
    ) -> list[str]:
        """Faz polling até o job finalizar com sucesso e retorna a lista de URLs."""
        deadline = self._monotonic() + timeout

        while True:
            job = self.get_export_job(export_id)
            status = job.get("status")

            if status == "success":
                urls = job.get("urls") or []
                if not urls:
                    raise CanvaExportError(
                        f"Export job '{export_id}' concluído sem URLs de download."
                    )
                return list(urls)

            if status == "failed":
                error_info = job.get("error") or {}
                code = error_info.get("code", "unknown_error")
                message = error_info.get("message", "Falha reportada pela API do Canva.")
                raise CanvaExportError(
                    f"Export job '{export_id}' falhou ({code}): {message}"
                )

            if self._monotonic() >= deadline:
                raise CanvaTimeoutError(
                    f"Timeout ({timeout:.0f}s) aguardando export job '{export_id}' "
                    f"(último status: '{status}')."
                )

            logger.debug(
                "Export job '%s' ainda em processamento (status=%s). Aguardando %.1fs...",
                export_id,
                status,
                poll_interval,
            )
            self._sleep(poll_interval)

    def download_file(self, url: str, destination: Path) -> Path:
        """Baixa um arquivo exportado via streaming e grava atomicamente em ``destination``."""
        destination.parent.mkdir(parents=True, exist_ok=True)
        temp_path = destination.with_suffix(f"{destination.suffix}.part")

        response = self._session.get(
            url,
            stream=True,
            timeout=max(self._request_timeout, 60.0),
        )
        if not response.ok:
            raise CanvaExportError(
                f"Falha ao baixar arquivo exportado ({response.status_code}): "
                f"{_extract_error_detail(response)}"
            )

        try:
            with temp_path.open("wb") as handle:
                for chunk in response.iter_content(chunk_size=65536):
                    if chunk:
                        handle.write(chunk)
            temp_path.replace(destination)
        except Exception:
            if temp_path.exists():
                temp_path.unlink(missing_ok=True)
            raise

        logger.info("Arquivo baixado com sucesso: %s", destination)
        return destination

    def export_bulletin_pages(
        self,
        design_id: str,
        output_dir: str | Path,
        *,
        page_kr: int = 1,
        page_pt: int = 2,
        export_quality: str = "regular",
        width: int | None = None,
        poll_interval: float = 2.0,
        timeout: float = 180.0,
    ) -> ExportedPages:
        """Exporta e baixa as 2 páginas do boletim (KR e PT) como ``kr.png`` e ``pt.png``."""
        out_dir = Path(output_dir)
        out_dir.mkdir(parents=True, exist_ok=True)

        # Renova explicitamente uma única vez antes de disparar os 2 jobs
        if not self._access_token:
            self.refresh_access_token()

        # Dispara os 2 jobs primeiro para que o Canva renderize ambos em paralelo
        kr_job_id = self.create_export_job(
            design_id=design_id,
            page=page_kr,
            export_quality=export_quality,
            width=width,
        )
        pt_job_id = self.create_export_job(
            design_id=design_id,
            page=page_pt,
            export_quality=export_quality,
            width=width,
        )

        kr_urls = self.wait_for_export(
            kr_job_id, poll_interval=poll_interval, timeout=timeout
        )
        pt_urls = self.wait_for_export(
            pt_job_id, poll_interval=poll_interval, timeout=timeout
        )

        kr_path = self.download_file(kr_urls[0], out_dir / "kr.png")
        pt_path = self.download_file(pt_urls[0], out_dir / "pt.png")

        return ExportedPages(kr_path=kr_path, pt_path=pt_path)


def run_local_oauth_flow(
    client_id: str,
    client_secret: str,
    *,
    host: str = DEFAULT_REDIRECT_HOST,
    port: int = DEFAULT_REDIRECT_PORT,
    scopes: tuple[str, ...] = DEFAULT_OAUTH_SCOPES,
    env_path: Path | None = Path(".env"),
    open_browser: bool = True,
) -> TokenPair:
    """Executa o fluxo OAuth 2.0 + PKCE local para obter o primeiro ``CANVA_REFRESH_TOKEN``."""
    if not client_id or not client_secret:
        raise CanvaAuthError(
            "Defina CANVA_CLIENT_ID e CANVA_CLIENT_SECRET antes de executar o fluxo OAuth."
        )

    redirect_uri = f"http://{host}:{port}{DEFAULT_REDIRECT_PATH}"
    code_verifier, code_challenge = generate_pkce_pair()
    expected_state = secrets.token_urlsafe(32)
    auth_url = build_authorization_url(
        client_id=client_id,
        redirect_uri=redirect_uri,
        code_challenge=code_challenge,
        state=expected_state,
        scopes=scopes,
    )

    callback_result: dict[str, str | None] = {
        "code": None,
        "state": None,
        "error": None,
        "error_description": None,
    }

    class _CallbackHandler(http.server.BaseHTTPRequestHandler):
        def do_GET(self) -> None:  # noqa: N802
            parsed = urllib.parse.urlparse(self.path)
            if parsed.path != DEFAULT_REDIRECT_PATH:
                self.send_response(404)
                self.end_headers()
                return

            query = urllib.parse.parse_qs(parsed.query)
            callback_result["code"] = (query.get("code") or [None])[0]
            callback_result["state"] = (query.get("state") or [None])[0]
            callback_result["error"] = (query.get("error") or [None])[0]
            callback_result["error_description"] = (
                query.get("error_description") or [None]
            )[0]

            ok = bool(callback_result["code"]) and not callback_result["error"]
            body = (
                "<html><body><h2>Autorizacao Canva concluida!</h2>"
                "<p>Voce ja pode fechar esta aba e voltar ao terminal.</p></body></html>"
                if ok
                else "<html><body><h2>Erro na autorizacao Canva.</h2>"
                "<p>Verifique os detalhes no terminal.</p></body></html>"
            )
            self.send_response(200 if ok else 400)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.end_headers()
            self.wfile.write(body.encode("utf-8"))

        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            return

    server = http.server.HTTPServer((host, port), _CallbackHandler)
    print(f"\nRedirect URI configurada: {redirect_uri}")
    print(f"Abrindo URL de autorização do Canva:\n{auth_url}\n")
    if open_browser:
        webbrowser.open(auth_url)

    print("Aguardando confirmação no navegador (Ctrl+C para cancelar)...")
    try:
        while callback_result["code"] is None and callback_result["error"] is None:
            server.handle_request()
    finally:
        server.server_close()

    if callback_result["error"]:
        raise CanvaAuthError(
            f"Autorização negada pelo Canva: {callback_result['error']} "
            f"({callback_result['error_description'] or ''})"
        )

    if callback_result["state"] != expected_state:
        raise CanvaAuthError("Parâmetro 'state' inválido no callback OAuth.")

    tokens = exchange_authorization_code(
        client_id=client_id,
        client_secret=client_secret,
        code=str(callback_result["code"]),
        code_verifier=code_verifier,
        redirect_uri=redirect_uri,
    )

    if env_path is not None and tokens.refresh_token:
        persist_refresh_token_to_env(env_path, tokens.refresh_token)
        print(f"\nCANVA_REFRESH_TOKEN salvo automaticamente em {env_path.resolve()}!")
    else:
        print(f"\nCANVA_REFRESH_TOKEN={tokens.refresh_token}")

    return tokens


def _build_cli_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Utilitário CLI da Canva Connect API (OAuth PKCE e teste de exportação)."
    )
    sub = parser.add_subparsers(dest="command", required=True)

    auth_cmd = sub.add_parser(
        "auth",
        help="Executa fluxo OAuth2 + PKCE local e salva CANVA_REFRESH_TOKEN no .env.",
    )
    auth_cmd.add_argument("--port", type=int, default=DEFAULT_REDIRECT_PORT)
    auth_cmd.add_argument("--no-browser", action="store_true")

    export_cmd = sub.add_parser(
        "export",
        help="Testa o download das páginas KR e PT do CANVA_DESIGN_ID configurado no .env.",
    )
    export_cmd.add_argument("--output-dir", type=Path, default=Path("output/canva_raw"))

    return parser


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    args = _build_cli_parser().parse_args()
    settings = Settings.from_env()

    if args.command == "auth":
        run_local_oauth_flow(
            client_id=settings.canva_client_id,
            client_secret=settings.canva_client_secret,
            port=args.port,
            open_browser=not args.no_browser,
        )
    elif args.command == "export":
        client = CanvaClient.from_settings(settings)
        exported = client.export_bulletin_pages(
            design_id=settings.canva_design_id,
            output_dir=args.output_dir,
            page_kr=settings.canva_page_kr,
            page_pt=settings.canva_page_pt,
            export_quality=settings.canva_export_quality,
            width=settings.canva_export_width,
        )
        print(f"KR exportado: {exported.kr_path}")
        print(f"PT exportado: {exported.pt_path}")


if __name__ == "__main__":
    main()
