# Monitoramento de leiloes online

Sistema independente para monitorar leiloes online, normalizar lotes, manter historico, aplicar filtros e enviar notificacoes por Telegram e e-mail.

## Analise e stack escolhida

Alternativas consideradas:

- Node.js: forte para apps web e automacao com Playwright, mas adiciona mais dependencias ao MVP.
- Python com frameworks externos: otimo para scraping, jobs e dados, mas FastAPI/Celery/SQLAlchemy exigiriam instalacao e mais operacao.
- Python somente com biblioteca padrao: menor custo, deploy simples, SQLite nativo, testes nativos e HTTP suficiente para um MVP operacional.
- PostgreSQL: melhor para escala e concorrencia, mas SQLite atende bem o inicio e simplifica deploy.
- MongoDB: flexivel, mas o dominio precisa de unicidade, historico e consultas relacionais.

Escolha final:

- Linguagem: Python 3.11+, por ser forte em scraping, automacao e processamento periodico.
- API e painel: `http.server` da biblioteca padrao, com API REST simples e painel web estatico.
- Banco: SQLite, com constraints para idempotencia e historico de alteracoes.
- Scraping: adaptadores com interface comum. Inclui coletor da listagem publica de veiculos da Freitas Leiloeiro, fixture JSON e adaptador HTTP JSON generico.
- Jobs: agendador interno com intervalo configuravel, suficiente para um unico processo.
- Notificacoes: Telegram via Bot API e e-mail via SMTP, ambos usando variaveis de ambiente.
- Deploy: Docker ou VM pequena. SQLite funciona no inicio; PostgreSQL e fila externa podem entrar quando houver volume.

## Arquitetura

Fluxo:

```text
Sites de leilao ou fixtures
        |
        v
Scrapers com interface comum
        |
        v
Normalizacao
        |
        v
SQLite
        |
        v
Filtros e analise
        |
        v
Oportunidades
        |
        v
Telegram e e-mail
```

Camadas principais:

- `auction_monitor/scrapers`: coletores plugaveis.
- `auction_monitor/database.py`: schema, persistencia, deduplicacao e historico.
- `auction_monitor/filtering.py`: regras de filtros do usuario.
- `auction_monitor/opportunities.py`: calculo deterministico de oportunidades.
- `auction_monitor/notifications.py`: Telegram, e-mail e prevencao de duplicidade.
- `auction_monitor/service.py`: orquestracao da coleta, analise e notificacao.
- `auction_monitor/api.py`: API REST e painel administrativo.

## Estrutura

```text
auction_monitor/
  api.py
  cli.py
  config.py
  database.py
  filtering.py
  models.py
  notifications.py
  opportunities.py
  scheduler.py
  service.py
  scrapers/
web/
  index.html
  main.jsx
  react.css
docs/
  scrapers.md
samples/
  lots.json
tests/
```

## Instalacao

O servidor em SQLite usa a biblioteca padrão do Python. Instale as dependências do painel e compile o React antes de abrir o sistema.

```bash
npm ci
npm run build
python -m auction_monitor.cli init-db
python -m auction_monitor.cli serve
```

Se quiser usar um arquivo `.env`, copie `.env.example` para `.env`. O sistema tambem aceita variaveis definidas diretamente no ambiente.

## Configuracao

Variaveis principais:

- `APP_HOST`: host da API.
- `APP_PORT`: porta da API.
- `APP_API_TOKEN`: token obrigatorio para acessar o painel e endpoints privados. O navegador troca esse token por uma sessao HttpOnly; ele nao fica salvo no localStorage.
- `DATABASE_PATH`: caminho do SQLite.
- `SCRAPE_INTERVAL_SECONDS`: intervalo entre coletas.
- `SCRAPER_FIXTURE_PATH`: fixture JSON usada quando "Dados de exemplo" e selecionado.
- `TELEGRAM_BOT_TOKEN` e `TELEGRAM_CHAT_ID`: envio por Telegram.
- `SMTP_*`: envio por e-mail.

O token administrativo fica na opção **Administração** da tela de login. Cada cliente tem seu próprio cadastro, sessão, régua de avaliação, favoritos, filtro salvo, relatórios, alertas e consumo. O catálogo da Freitas e as referências públicas de preço são compartilhados. A conta de cliente não tem acesso aos endpoints administrativos.

## Execucao local

Inicializar banco:

```bash
python -m auction_monitor.cli init-db
```

Executar uma coleta:

```bash
python -m auction_monitor.cli run-once
```

Subir API e painel:

```bash
python -m auction_monitor.cli serve
```

Acesse `http://127.0.0.1:8080` e informe o valor de `APP_API_TOKEN` na tela de login. Sem esse valor, o servidor permanece sem acesso aos dados privados.

No topo do painel, escolha o site e clique em "Selecionar". A Freitas Leiloeiro vem selecionada por padrao. A sessao administrativa e criada em cookie HttpOnly apos o login e expira em 12 horas. Os filtros sao criados por escolhas de preco, ano e marca. O agendador usa a mesma selecao de site. A opcao "Dados de exemplo" serve apenas para testes locais.

O coletor Freitas consulta a listagem publica de veiculos por paginas. Ele salva os campos visiveis no cartao do lote; campos ausentes, como quilometragem e documentacao detalhada, ficam vazios. O site pode alterar sua estrutura ou limitar acesso automatizado; nesse caso, o painel mostra o erro da coleta.

Uma coleta publica os dados básicos primeiro e busca as taxas em seguida. Uma falha preserva os dados já coletados. A interface indica a última coleta concluída, lotes que saíram da listagem e taxas desatualizadas ou indisponíveis. O filtro pesquisa todo o catálogo e a interface carrega os cards em grupos de 36.

A tela de oportunidades mostra apenas lotes ativos, atualizados, aprovados pela IA e dentro do teto de revenda. Avarias graves declaradas geram descarte. Uma referência FIPE ambígua aparece como estimativa e impede a aprovação automática.

O teto de lance segue o criterio de revenda informado: ano-modelo anterior a 2020 usa FIPE menos 30%; 2020 em diante usa FIPE menos 20%. Com comissao percentual `c` e despesas fixas `d`, o lance maximo e `(FIPE * (1 - desconto) - d) / (1 + c)`. O calculo nao inclui reparos, transporte, tributos, regularizacao ou outros custos nao publicados. A análise consulta a API FIPE com os dados do anúncio. Confira o edital e valide a versão exata antes de ofertar.

A análise sob demanda usa `GEMINI_API_KEY` no servidor. Por padrão, `GEMINI_MODEL=gemini-3.8-flash` gera uma resposta estruturada a partir do anúncio, da régua, dos custos e de até três fotos públicas. A fila mantém a solicitação após recarregar a página. A análise pode ser salva em PDF pela impressão do navegador ou exportada em CSV para Excel. Analises com os mesmos dados e critérios são reaproveitadas para o mesmo cliente.

## Operação do SaaS

- **Piloto local.** Com o frontend compilado, execute `python -m auction_monitor.cli add-pilot cliente@exemplo.com`, informe uma senha inicial e inicie `python -m auction_monitor.cli serve`. Para receber confirmações e recuperação por e-mail, configure `PUBLIC_URL`, `SMTP_HOST`, `SMTP_FROM` e as credenciais SMTP. Ative `REGISTRATION_ENABLED=true` quando quiser abertura de novos cadastros.
- **Piloto no Render Free.** Use um único Web Service com `SEPARATE_WORKERS=false`. Defina `PILOT_EMAIL` e `PILOT_PASSWORD` no ambiente do Render para criar a conta de teste no início do servidor. Escolha uma senha exclusiva de 12 a 128 caracteres. O e-mail e a senha são usados na tela de login, com o papel de cliente. Se a conta já existe, a configuração mantém a senha e o plano atuais. No plano gratuito, o SQLite é recriado após reinicializações e a conta volta a ser provisionada. Favoritos e análises desse banco são temporários.
- **Limites.** `CUSTOMER_DAILY_LIMIT=10` vale por cliente. Os planos Inicial, Profissional e Equipe têm 100, 300 e 1.000 análises por mês, respectivamente. O plano Piloto tem 300. As cotas reiniciam no horário de São Paulo. `AI_DAILY_LIMIT` é o teto de chamadas de geração da instalação. O exemplo local usa 10 e o Blueprint SaaS usa 200, que cobre até 20 clientes no limite diário se houver cota suficiente no provedor. `MARKET_DAILY_LIMIT` limita as consultas novas ao ReefAPI.
- **Publicação sem Docker.** Use `render.saas.yaml` como Blueprint separado no Render. Ele descreve serviço web, processo de coleta, processo de análise e PostgreSQL. Esses recursos são pagos. Para o volume atual, valide o plano e o limite de consumo antes de criar os serviços. Configure SMTP no serviço web para cadastro e no coletor para alertas. Use `PUBLIC_URL` se houver domínio próprio. O endereço do serviço no Render é usado por padrão.
- **Stripe.** Configure `STRIPE_SECRET_KEY`, `STRIPE_WEBHOOK_SECRET` e os IDs dos preços recorrentes mensais em `STRIPE_PRICE_BASIC`, `STRIPE_PRICE_PRO` e `STRIPE_PRICE_TEAM`. Habilite o portal do cliente. Cadastre `POST /api/billing/webhook` para `customer.subscription.created`, `customer.subscription.updated` e `customer.subscription.deleted`. Teste assinatura, cancelamento e falta de pagamento no modo de testes antes de aceitar clientes pagantes. Consulte a [documentação de assinaturas do Stripe](https://docs.stripe.com/billing/subscriptions/webhooks).
- **Migração.** Instale `pip install -r requirements-saas.txt`, aponte `DATABASE_URL` para um PostgreSQL vazio e rode `python -m auction_monitor.cli import-sqlite caminho/do/backup.sqlite3` antes de iniciar os workers. O comando preserva IDs, históricos e dados existentes. Sessões antigas e travas temporárias ficam de fora, portanto peça aos usuários para entrar novamente. Use uma cópia do banco SQLite e verifique as contagens após importar.
- **Backup e alertas.** O PostgreSQL pago do Render oferece [recuperação para um ponto no tempo](https://render.com/docs/postgresql-backups). Em instalações próprias, configure `BACKUP_DIRECTORY` no worker para gerar uma cópia diária com retenção das sete mais recentes. Para PostgreSQL, instale `pg_dump`. Faça uma restauração de teste antes do lançamento. Configure Telegram ou SMTP administrativo no coletor para receber alertas de falha. A aba Administração mostra o horário da última coleta e o último sinal do worker.
- **Privacidade.** O cliente pode exportar seus dados e excluir a conta pelo painel. O produto guarda dados de conta, preferências e histórico de análises. Antes de abrir o cadastro ao público, publique os termos e a política de privacidade com o contato responsável e defina prazos de retenção e atendimento a solicitações. Substitua chaves que tenham sido compartilhadas e armazene os novos valores apenas nas variáveis secretas do servidor.

`python -m auction_monitor.cli check-gemini` verifica a chave e a disponibilidade do modelo no provedor sem gerar conteúdo.

## API

### Referencia de mercado Webmotors

O painel exibe a referência de mercado quando a análise sob demanda identifica uma versão compatível. A consulta via ReefAPI usa marca, modelo, ano-modelo e estado opcional. Os endpoints administrativos também permitem consultar e selecionar uma versão.
O servidor calcula mediana e faixa para essa versao, com minimo de tres anuncios;
amostras menores ficam sinalizadas. Anuncios repetidos, de outro ano/modelo/estado,
blindados, novos e com passagem por leilao declarada sao removidos. Precos extremos
sao filtrados pelo intervalo interquartil quando ha quatro ou mais observacoes.
A amostra e a primeira pagina de ate 100 anuncios por relevancia, nao um censo do mercado.
Quilometragem e estado de conservacao nao sao ajustados no calculo.

Configure `REEF_API_KEY` somente no servidor. A chave nao aparece na interface ou nas
respostas da API local. Consultas identicas sao reutilizadas por 24 horas, e
`MARKET_DAILY_LIMIT` limita novas tentativas por dia (20 por padrao).
Os precos sao anunciados, nao valores de vendas concluidas; o teto FIPE permanece
inalterado. O resumo de mercado salvo passa a compor as evidencias da analise de IA.
Nao e necessario instalar um MCP no Codex para o painel acessar a API REST.
Documentacao do provedor: https://reefapi.com/docs/webmotors.

### Teste da API FIPE gratuita

O conector `auction_monitor/fipe.py` consulta a API v2 de Deivid Fortuna / Parallelum.
O token opcional fica na variavel `FIPE_API_TOKEN`, enviada apenas ao servidor do provedor
no header `X-Subscription-Token`. Sem token, usa o acesso publico. A documentacao esta em
https://deividfortuna.github.io/fipe/v2/.

Para testar uma versao especifica sem alterar os lotes:

```bash
python -m auction_monitor.cli fipe-test 22 6915 2018-5
```

Esse exemplo consulta Ford Ka SE/SE Plus 1.0 Flex 2018. O resultado inclui valor, código FIPE e mês de referência. O comando verifica a integração sem gravar dados nos lotes.

Endpoints publicos:

- `GET /api/health`

Endpoints de sessao:

- `GET /api/auth/status`
- `POST /api/auth/login` com e-mail e senha ou `{"token":"..."}` para o administrador
- `POST /api/auth/logout`

Catálogo, preferências e solicitação de análise aceitam a sessão do cliente. Endpoints administrativos exigem sessão administrativa ou `Authorization: Bearer <APP_API_TOKEN>`.

Endpoints privados:

- `GET /api/lots`
- `GET /api/opportunities`
- `GET /api/notifications`
- `GET /api/filters`
- `GET /api/sources`
- `GET /api/candidates`
- `GET /api/ai/status`

Endpoints administrativos exigem `Authorization: Bearer <APP_API_TOKEN>`:

- `POST /api/run`
- `POST /api/source` com `{"source":"freitas"}` ou `{"source":"sample"}`
- `POST /api/filters`
- `PUT /api/filters/{id}`
- `DELETE /api/filters/{id}`
- `POST /api/lots/{id}/reference`

`POST /api/lots/{id}/analyze` coloca uma análise na fila e retorna `job_id`. Consulte o estado e o resultado em `GET /api/analysis-jobs/{job_id}` com a mesma conta.

## Telegram

Crie um bot no BotFather, obtenha o token e configure:

```text
TELEGRAM_BOT_TOKEN=...
TELEGRAM_CHAT_ID=...
```

Sem essas variaveis, o sistema registra a notificacao como ignorada por canal nao configurado, sem quebrar a execucao.

## E-mail

Configure SMTP:

```text
SMTP_HOST=smtp.exemplo.com
SMTP_PORT=587
SMTP_USERNAME=...
SMTP_PASSWORD=...
SMTP_FROM=alertas@exemplo.com
SMTP_TO=voce@exemplo.com
SMTP_USE_TLS=true
```

## Como criar filtros

Exemplo de payload:

```json
{
  "name": "Veiculos SP ate 40 mil",
  "criteria": {
    "category": "veiculos",
    "state": "SP",
    "max_price": 40000,
    "min_year": 2018,
    "brands": ["Honda", "Toyota", "Volkswagen"],
    "min_discount_percent": 20
  },
  "channels": ["telegram", "email"],
  "active": true
}
```

## Como adicionar um novo site de leilao

1. Analise a fonte real: API publica, API interna, HTML ou JavaScript.
2. Verifique termos de uso e robots.txt.
3. Crie um adaptador em `auction_monitor/scrapers/`.
4. Implemente a interface `AuctionScraper`.
5. Retorne apenas campos disponiveis na fonte.
6. Registre o scraper em `auction_monitor/service.py`.

Veja `docs/scrapers.md`.

## Testes

```bash
python -m unittest discover -s tests
```

Os testes cobrem filtros, oportunidades, deduplicacao, historico, notificacoes, parser da Freitas e selecao da fonte.

## Producao

Para baixo custo, use uma VM pequena ou container unico com volume persistente para `data/`.

Para produção multiusuário, use PostgreSQL e os processos separados descritos na seção Operação do SaaS.

## Limitacoes atuais

- A Freitas e a primeira fonte real; a integracao le apenas a listagem publica de veiculos e depende da estrutura atual do site.
- Fontes adicionais precisam de adaptadores especificos.
- Browser automation pode ser adicionada quando um site exigir JavaScript.

## Proximos passos

- Revisar periodicamente a estrutura e as regras de acesso da Freitas.
- Validar coleta, taxas, integrações e experiência de assinatura com um grupo piloto antes da abertura pública.
