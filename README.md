# yp-boletim-auto

Automação semanal de extração, diagramação e distribuição do boletim dominical bilíngue (**Coreano e Português**) da **Igreja Yonhap** (`igrejayonhap.com.br`).

O projeto substitui o download manual no Canva, a diagramação manual no Word e o upload manual no Google Drive por um pipeline automatizado em Python pensado para execução agendada no **Google Cloud Run Jobs + Cloud Scheduler** (e execução manual sob demanda).

---

## Artefatos Gerados

A partir das 2 páginas do design do boletim no Canva (`KR` e `PT`, `5000 x 3524 px`), o motor geométrico (`PyMuPDF`) compõe automaticamente 4 arquivos prefixados com a data do domingo alvo (`{YYYY-MM-DD}_`), sem bordas externas adicionais no padrão ISO A4 (`595.28 x 841.89 pt`):

| Arquivo | Formato | Páginas | Conteúdo / Finalidade |
| :--- | :--- | :---: | :--- |
| `{YYYY-MM-DD}_frente_verso.pdf` | A4 Horizontal | 2 | Pág. 1: Coreano (`KR`) • Pág. 2: Português (`PT`) — impressão bilíngue frente e verso |
| `{YYYY-MM-DD}_compacto.pdf` | A4 Vertical | 1 | Topo: Coreano (`KR`) • Base: Português (`PT`) — versão digital e embed do site (`boletim.pdf`) |
| `{YYYY-MM-DD}_impresso_kr.pdf` | A4 Horizontal | 2 | Pág. 1: Coreano (`KR`) • Pág. 2: Coreano (`KR`) — impressão exclusiva em coreano (2 páginas) |
| `{YYYY-MM-DD}_boletim_whatsapp.png` | PNG (300 DPI) | 1 | Renderização em alta nitidez (`2481 x 3508 px`) do `compacto.pdf` para publicação no WhatsApp |

---

## Status de Implementação

Consulte o plano detalhado em [`PLAN.md`](./PLAN.md).

- [x] **Task 1 — Scaffold & Layout Engine:** estrutura do projeto, cálculo automático do domingo alvo (`src/config.py`) e composição geométrica PDF/PNG (`src/pdf_composer.py`).
- [x] **Task 2 — Canva Client:** integração com Canva Connect API v1 (`src/canva_client.py`), fluxo OAuth 2.0 + PKCE local, rotação automática de `refresh_token` e exportação PNG Pro em alta resolução.
- [ ] **Task 3 — Google Drive Uploader:** upload na pasta histórica datada no Shared Drive e atualização *in-place* do `boletim.pdf` do site.
- [ ] **Task 4 — Notificador de E-mail:** envio automático via SMTP Google Workspace para `ypcom.tech@igrejayonhap.com.br` com link do Drive e imagem do WhatsApp anexa.
- [ ] **Task 5 — Orquestrador & CLI:** entrypoint completo (`src/main.py`) com `--dry-run` e `--date YYYY-MM-DD`.
- [ ] **Task 6 — Container & Deploy GCP:** `Dockerfile`, Secret Manager, Cloud Run Job e Cloud Scheduler (`0 21 * * 5`, `America/Sao_Paulo`).

---

## Estrutura do Repositório

```text
yp-boletim-auto/
├── PLAN.md
├── README.md
├── .env.example
├── .gitignore
├── requirements.txt
├── requirements-dev.txt
├── src/
│   ├── __init__.py
│   ├── config.py            # Variáveis de ambiente, Secret Manager e cálculo do domingo
│   ├── canva_client.py      # Canva Connect API (OAuth2 PKCE, refresh rotativo e export PNG)
│   └── pdf_composer.py      # Diagramação geométrica A4 e renderização PNG 300 DPI
├── tests/
│   ├── fixtures/            # Imagens reais de referência (KR.png e PT.png)
│   ├── test_layouts.py      # Testes geométricos e gerador de preview local
│   └── test_canva_client.py # Testes unitários do cliente Canva (mocks HTTP)
└── deploy/                  # Scripts de provisionamento GCP (Task 6)
```

---

## Configuração e Uso Local

### 1. Pré-requisitos

* **Python 3.11+**
* [`uv`](https://docs.astral.sh/uv/) (recomendado) ou `pip`

### 2. Criar ambiente virtual e instalar dependências

Com `uv` (Windows PowerShell):

```powershell
uv venv .venv
.venv\Scripts\Activate.ps1
uv pip install -r requirements-dev.txt
```

Ou com `pip` padrão:

```powershell
python -m venv .venv
.venv\Scripts\Activate.ps1
pip install -r requirements-dev.txt
```

### 3. Configurar variáveis de ambiente

Copie `.env.example` para `.env` (o arquivo `.env` já está protegido no `.gitignore`):

```powershell
Copy-Item .env.example .env
```

---

## Conexão com a Canva Connect API

1. Acesse [Canva Developer Portal](https://www.canva.com/developers/) → **Your apps** → **Create an app**.
2. Em **Outside Canva (Connect API)**:
   * Copie o **Client ID** e gere o **Client Secret**.
   * Em **Authentication / Authorized redirects**, cadastre:
     ```text
     http://127.0.0.1:8765/oauth/callback
     ```
   * Em **Scopes**, habilite `design:content:read` e `design:meta:read`.
3. Preencha `CANVA_CLIENT_ID`, `CANVA_CLIENT_SECRET` e `CANVA_DESIGN_ID` no seu `.env`.
4. Gere o primeiro `CANVA_REFRESH_TOKEN` automaticamente via OAuth2 + PKCE:
   ```powershell
   python -m src.canva_client auth
   ```
5. Teste a exportação das páginas `KR` e `PT` (salvas em `output/canva_raw/`):
   ```powershell
   python -m src.canva_client export
   ```

> **Nota sobre rotação de token:** o Canva invalida cada `refresh_token` após um único uso. O `CanvaClient` atualiza automaticamente o novo `CANVA_REFRESH_TOKEN` no `.env` (em execuções locais) ou cria uma nova versão no **GCP Secret Manager** (quando executado no Cloud Run).

---

## Testes e Validação Visual

Executar toda a suíte de testes automatizados:

```powershell
pytest -v
```

Gerar localmente os 4 artefatos em `output/` usando as imagens de referência (`tests/fixtures/`):

```powershell
$env:PYTHONPATH="."
python tests/test_layouts.py
```
