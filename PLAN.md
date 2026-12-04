# PLAN.md — Automação do Boletim Semanal de Culto

## 1. Contexto e Objetivo

Automatizar o pipeline semanal de geração, diagramação e distribuição do boletim de culto bilíngue (Coreano e Português) da igreja (`igrejayonhap.com.br`), eliminando o download manual no Canva, a diagramação no Microsoft Word e o upload manual no Google Drive, além de notificar automaticamente a equipe de comunicação por e-mail com a arte pronta para publicação no canal do WhatsApp.

### Gatilhos de Execução

1. **Agendado (Automático):** Toda **sexta-feira às 20h00** (`America/Sao_Paulo`) via Google Cloud Scheduler.

2. **Manual (Sob demanda):** Acionado a qualquer momento (ex: sábado, após alterações de última hora) via console GCP, CLI ou endpoint/botão interno para a equipe de comunicação.

## 2. Arquitetura e Stack Tecnológica

* **Linguagem:** Python 3.11+

* **Manipulação de PDF e Imagem:** `PyMuPDF` (`fitz`) e `Pillow` (substituindo 100% o Microsoft Word).

* **Integrações Externas:**

  * **Canva Connect API:** Exportação das 2 páginas do design único do boletim (KR e PT) em PNG de alta resolução (300 DPI).

  * **Google Drive API v3:** Criação de pastas datadas no Shared Drive da igreja e atualização *in-place* do arquivo do site (`boletim.pdf`).

  * **Gmail API v1:** Envio de e-mail automático *keyless* (Service Account + *Domain-Wide Delegation*) para o Google Group `ypcom.tech@igrejayonhap.com.br` com anexo e links diretos.

* **Infraestrutura Cloud (GCP):**

  * **Cloud Run Jobs:** Execução *serverless* do container Python.

  * **Cloud Scheduler:** Agendamento semanal (`0 20 * * 5`).

  * **Secret Manager:** Armazenamento seguro de tokens OAuth do Canva e credenciais.

## 3. Fluxo de Dados e Regras de Negócio

### Etapa 0: Resolução da Data Alvo (Domingo de Referência)

* Antes de gerar os arquivos, calcular automaticamente a data do **domingo correspondente** no formato `YYYY-MM-DD`:

  * Se executado no próprio domingo, usar a data do dia.

  * Se executado de segunda a sábado (ex: sexta às 20h ou sábado), avançar para o domingo imediatamente seguinte.

  * Permitir override manual via argumento CLI `--date YYYY-MM-DD`.

### Etapa 1: Extração do Canva (`src/canva_client.py`)

* Autenticar na Canva Connect API usando `CANVA_CLIENT_ID`, `CANVA_CLIENT_SECRET` e `CANVA_REFRESH_TOKEN` (renovando o `access_token` automaticamente a cada execução).

* Consultar o design `CANVA_DESIGN_ID` (projeto único contendo **apenas 2 páginas** em formato horizontal/landscape: Coreano e Português).

* Solicitar exportação (`POST /v1/exports`) em formato **PNG** (qualidade máxima / 300 DPI) das 2 páginas mapeadas:

  * `CANVA_PAGE_KR` (página em Coreano, ex: página 1)

  * `CANVA_PAGE_PT` (página em Português, ex: página 2)

* Aguardar conclusão do job de exportação (*polling*) e baixar os 2 arquivos PNG para `/tmp/canva_raw/` (`kr.png` e `pt.png`).

### Etapa 2: Diagramação Geométrica e Artefatos (`src/pdf_composer.py`)

Usar `PyMuPDF` (`pymupdf`) com dimensões padrão A4 (`595 x 842 pt` retrato / `842 x 595 pt` paisagem) para compor os **4 artefatos finais** em `/tmp/output/`, prefixados com `{YYYY-MM-DD}_`:

1. **`{YYYY-MM-DD}_frente_verso.pdf` (Impressão Bilíngue Frente e Verso):**

   * Formato: **A4 Horizontal (Landscape - 842 x 595 pt)**, **2 páginas**.

   * **Página 1 (`x: 0..842, y: 0..595`):** Imagem `KR` (`kr.png`) ocupando a página inteira.

   * **Página 2 (`x: 0..842, y: 0..595`):** Imagem `PT` (`pt.png`) ocupando a página inteira.

   * *Nota:* Manter proporção da imagem original centralizada em cada página sem distorção, com margem externa `0 pt` (full-bleed no tamanho padrão A4 `595.28 x 841.89 pt`, aproveitando a margem interna já existente no design do Canva).

2. **`{YYYY-MM-DD}_compacto.pdf` (Versão Digital / Base para o Site):**

   * Formato: **A4 Vertical (Portrait - 595 x 842 pt)**, **1 página**.

   * **Metade superior (`x: 0..595, y: 0..421`):** Imagem `KR` (`kr.png`).

   * **Metade inferior (`x: 0..595, y: 421..842`):** Imagem `PT` (`pt.png`).

3. **`{YYYY-MM-DD}_impresso_kr.pdf` (Impressão Exclusiva Coreano - 2 páginas):**

   * Formato: **A4 Horizontal (Landscape - 842 x 595 pt)**, **2 páginas**.

   * **Página 1 (`x: 0..842, y: 0..595`):** Imagem `KR` (`kr.png`) ocupando a página inteira.

   * **Página 2 (`x: 0..842, y: 0..595`):** Imagem `KR` (`kr.png`) ocupando a página inteira (duplicada para impressão frente e verso ou 2 páginas por folha para corte ao meio).

4. **`{YYYY-MM-DD}_boletim_whatsapp.png` (Envio Canal WhatsApp):**

   * Renderizar a página única de `{YYYY-MM-DD}_compacto.pdf` em imagem PNG (300 DPI, `matrix = pymupdf.Matrix(300/72, 300/72)`) otimizada para visualização mobile no WhatsApp.

### Etapa 3: Upload e Atualização no Google Drive (`src/drive_uploader.py`)

* **Autenticação:** Application Default Credentials (`google.auth.default()`) — operando sem chave JSON via Service Account Impersonation localmente e identidade anexada no Cloud Run Job.

* **Importante:** Todas as chamadas da Drive API devem incluir `supportsAllDrives=True` (e `includeItemsFromAllDrives=True` nas listagens) para operar dentro do **Drive Compartilhado (Shared Drive)** da igreja.

* **Pasta Anual e Subpasta Datada (Arquivo Histórico):**

  * Dentro da pasta raiz do boletim (`DRIVE_HISTORY_FOLDER_ID`), buscar se já existe uma subpasta do ano `{YYYY}` (ex: `2026`). Se não existir (ex: virada de ano), criá-la automaticamente.

  * Dentro da pasta `{YYYY}`, buscar se já existe uma subpasta da semana `{YYYY-MM-DD}` (ex: `2026-12-06`).

  * Se não existir, criar a pasta `{YYYY-MM-DD}` dentro de `{YYYY}` e capturar seu `webViewLink` (URL direta da pasta).

  * Fazer upload dos 4 arquivos prefixados (`{YYYY-MM-DD}_frente_verso.pdf`, `{YYYY-MM-DD}_compacto.pdf`, `{YYYY-MM-DD}_impresso_kr.pdf`, `{YYYY-MM-DD}_boletim_whatsapp.png`). Se já existirem arquivos com esses nomes na pasta (ex: reexecução no sábado), atualizar o conteúdo deles (`files().update`) para evitar duplicidade.

* **Substituição no Site (`boletim.pdf` — Preservando Embed ID):**

  * No arquivo do site (`DRIVE_SITE_FILE_ID`, opcionalmente validado contra `DRIVE_SITE_FOLDER_ID`), **NÃO** apagar, criar novo arquivo nem renomear o arquivo de destino.

  * Executar `service.files().update(fileId=DRIVE_SITE_FILE_ID, media_body=MediaFileUpload('{YYYY-MM-DD}_compacto.pdf'), supportsAllDrives=True)` para substituir o conteúdo binário do **`boletim.pdf`** existente, mantendo seu nome (`boletim.pdf`) e o link embedado no site intactos.

### Etapa 4: Notificação por E-mail para a Comunicação (`src/email_notifier.py`)

* Ao concluir os uploads no Drive, disparar um e-mail automático para o Google Group da equipe de comunicação (`NOTIFY_EMAIL_TO=ypcom.tech@igrejayonhap.com.br`):

  * **Método de envio:** **Gmail API v1** via Service Account *keyless* (`google.auth.iam.Signer` + *Domain-Wide Delegation* restrita ao escopo `https://www.googleapis.com/auth/gmail.send`, personificando a conta institucional `SENDER_EMAIL=ypcom@igrejayonhap.com.br`).

  * **Assunto:** `[Boletim Dominical] Arquivos prontos - {DD/MM/YYYY}`

  * **Corpo do E-mail (Texto + HTML):**

    * Aviso de que o boletim foi diagramado, salvo no histórico e atualizado no site (`boletim.pdf`).

    * Link direto (`webViewLink`) para a pasta datada `{YYYY-MM-DD}` no Shared Drive (para download dos arquivos de impressão `frente_verso.pdf` e `impresso_kr.pdf`).

    * Instrução breve lembrando de postar a imagem anexa no Canal do WhatsApp da igreja.

  * **Anexo:** Anexar diretamente o arquivo `{YYYY-MM-DD}_boletim_whatsapp.png` para que qualquer administrador do canal consiga baixar e postar no WhatsApp pelo celular em segundos.

* *Nota de resiliência:* Executar o envio de e-mail dentro de um bloco `try/except` isolado no orquestrador, garantindo que eventual falha de envio não invalide os uploads já concluídos no Drive/Site.

*(Nota: A integração direta com mensageiros instantâneos — Telegram, Discord ou KakaoTalk — fica mapeada como evolução futura em um módulo opcional `src/chat_notifier.py`).*

## 4. Estrutura de Diretórios Esperada

```text
yp-boletim-auto/
├── PLAN.md
├── .env.example
├── .gitignore
├── requirements.txt
├── Dockerfile
├── src/
│   ├── __init__.py
│   ├── config.py            # Carregamento de env vars, Secret Manager e cálculo do domingo
│   ├── canva_client.py      # Integração Canva Connect API (export das 2 páginas KR e PT)
│   ├── pdf_composer.py      # Composição geométrica com PyMuPDF (com prefixo YYYY-MM-DD)
│   ├── drive_uploader.py    # Operações no Shared Drive (pastas e update in-place do boletim.pdf)
│   ├── email_notifier.py    # Envio de e-mail com anexo PNG e link do Drive para ypcom.tech@
│   └── main.py              # CLI / Entrypoint do Cloud Run Job
├── tests/
│   ├── __init__.py
│   ├── fixtures/            # Imagens de exemplo KR.jpg e PT.jpg para testes locais
│   └── test_layouts.py      # Teste local com imagens reais/dummy KR e PT
└── deploy/
    └── setup_gcp.sh         # Provisionamento IAM, Artifact Registry, Cloud Run Job e Scheduler
```

## 5. Variáveis de Ambiente (`.env.example`)

```env
GCP_PROJECT_ID=seu-projeto-gcp
GCP_REGION=us-central1

# Canva Connect API (Projeto de 2 páginas: KR e PT)
CANVA_CLIENT_ID=
CANVA_CLIENT_SECRET=
CANVA_REFRESH_TOKEN=
CANVA_DESIGN_ID=
CANVA_PAGE_KR=1
CANVA_PAGE_PT=2

# Google Drive (Shared Drive)
DRIVE_HISTORY_FOLDER_ID=
DRIVE_SITE_FOLDER_ID=
DRIVE_SITE_FILE_ID=

# Notificação por E-mail (Gmail API + Domain-Wide Delegation)
NOTIFY_EMAIL_TO=ypcom.tech@igrejayonhap.com.br
SENDER_EMAIL=ypcom@igrejayonhap.com.br
```

## 6. Roteiro de Implementação (Tasks para os Agentes)

* [x] **Task 1 (Scaffold & Layout Engine):** Criar estrutura de pastas do repositório `yp-boletim-auto`, `.gitignore`, `requirements.txt`, `src/config.py` (incluindo função `get_target_sunday()`), `src/pdf_composer.py` e `tests/test_layouts.py`. Rodar o teste localmente usando as imagens de exemplo (`tests/fixtures/KR.png` e `tests/fixtures/PT.png`) gerando os 4 artefatos prefixados com a data do próximo domingo para validação visual.

* [x] **Task 2 (Canva Client):** Implementar `src/canva_client.py` com suporte a refresh token OAuth2, disparo de export job em PNG das 2 páginas (`CANVA_PAGE_KR` e `CANVA_PAGE_PT`) e download assíncrono/polling.

* [x] **Task 3 (Google Drive Uploader):** Implementar `src/drive_uploader.py` com suporte a Shared Drives, criação/reuso da hierarquia `{YYYY}/{YYYY-MM-DD}` dentro de `DRIVE_HISTORY_FOLDER_ID` (retornando o `webViewLink` da pasta da semana) e atualização *in-place* do `DRIVE_SITE_FILE_ID` (`boletim.pdf`).

* [x] **Task 4 (Notificador de E-mail):** Implementar `src/email_notifier.py` para enviar e-mail HTML/texto via Gmail API v1 (*keyless* com *Domain-Wide Delegation* na conta `SENDER_EMAIL`) para `ypcom.tech@igrejayonhap.com.br` contendo o link da pasta do Drive e o arquivo `{YYYY-MM-DD}_boletim_whatsapp.png` em anexo.

* [x] **Task 5 (Orquestrador & CLI):** Implementar `src/main.py` integrando todas as etapas com logs estruturados, tratamento de erros e flags `--dry-run` e `--date YYYY-MM-DD`.

* [x] **Task 6 (Container & Deploy GCP):** Criar `Dockerfile` otimizado e scripts `deploy/setup_gcp.sh` / `deploy/setup_gcp.ps1` configurando Service Account com permissões mínimas, Secret Manager, Cloud Run Job e Cloud Scheduler (`0 20 * * 5`, timezone `America/Sao_Paulo`), além de scripts `deploy/trigger_manual.sh` / `deploy/trigger_manual.ps1` (e botão nativo no Console GCP) para disparo manual aos sábados.