# Fall

Aplicação pessoal para centralizar, analisar e visualizar as finanças do usuário, incluindo contas, transações, cartões, dívidas, investimentos e patrimônio.

## Backend: estado atual

Este repositório contém a API FastAPI com login, identificação e encerramento de sessão, os endpoints autenticados de Connect Token e associação Pluggy, um adaptador server-to-server e a base executável do worker. Esta etapa prepara a alimentação da planilha, sem criar o app web. A página `/admin/connections` e o Widget ficam para o escopo futuro do app, ainda inexistente; não há ainda rotas de dados financeiros nem tarefas agendadas. As regras de produto e os tickets permanecem fora deste repositório, no diretório pai do workspace original.

## Pré-requisitos e instalação

- Python 3.11 ou superior.
- [uv](https://docs.astral.sh/uv/getting-started/installation/) para instalar exatamente as versões registradas em `uv.lock`.
- Docker com Compose para iniciar os bancos locais.

Na raiz deste repositório:

```sh
uv sync --locked
```

O comando cria `.venv/` e instala as dependências de execução e de desenvolvimento. Não é necessário configurar uma VPS para executar esta base localmente.

## Ambientes

Defina `FALL_ENVIRONMENT` antes de iniciar cada processo. Os valores aceitos são `development`, `test`, `staging` e `production`. Não existe ambiente implícito: um valor ausente ou inválido impede a inicialização. O arquivo `.env.example` mostra URLs somente para bancos locais e exemplos sem credenciais reais para outros ambientes; a aplicação não carrega esse arquivo automaticamente.

| Perfil | `/openapi.json` | `/docs` | `/redoc` |
| --- | --- | --- | --- |
| `development` | Disponível | Disponível | Disponível |
| `test` | Disponível | Disponível | Desabilitado |
| `staging` | Disponível para validação de contrato | Desabilitado | Desabilitado |
| `production` | Desabilitado | Desabilitado | Desabilitado |

API e worker exigem o perfil para iniciar. A URL PostgreSQL correspondente é obrigatória nos comandos de migração, no login e na validação de uma sessão com token bem formado; as rotas de conexão também exigem o banco para persistir o item validado. Saúde não abre conexão ao banco. A documentação disponível exige sessão e, portanto, valida a sessão no banco; documentação desabilitada permanece indisponível mesmo com sessão válida.

### Credenciais de servidor da Pluggy

Defina `FALL_PLUGGY_CLIENT_ID` e `FALL_PLUGGY_CLIENT_SECRET` no ambiente do processo que utilizar a integração. O adaptador exige ambos antes de chamar a Pluggy e não inclui seus valores em erros ou representações de configuração. `.env.example` contém apenas nomes comentados e não é carregado automaticamente. Não grave credenciais reais no repositório.

## Contratos de acesso

`fall.api.access` expõe `POST /v1/sessions` e define os formatos de credenciais, emissão de sessão e identificação do usuário. `fall.application.access` define as portas de usuário, sessão, hash de senha e material de sessão. `fall.application.sessions.create_session` autentica o usuário ativo e cria uma sessão usando essas portas e `Clock`, sem depender do transporte ou do PostgreSQL. `POST /v1/connections/connect-token` deriva a identidade da sessão autenticada; `POST /v1/connections` consulta o item na Pluggy e persiste somente após validar proprietário, Conector 200 e estado final. `GET /v1/connections` e `GET /v1/connections/{id}` consultam apenas conexões do proprietário autenticado e retornam ID local, ambiente, estado e instantes, sem expor `external_item_id` nem consultar a Pluggy. `PATCH /v1/connections/{id}` permite definir explicitamente `status` como `active` ou `suspended`; a mudança é local, não revoga o item na Pluggy e preserva a associação e seu histórico. Uma solicitação que repete o estado atual não altera `updated_at`. Casos de uso que iniciem leituras por uma conexão usam `fall.application.connection_reads.read_from_active_connection`, que verifica proprietário e estado antes de chamar o leitor; leituras iniciadas antes da suspensão podem terminar. O worker ainda não aplica suspensão ao agendamento; essa regra pertence ao Módulo 6.

`GET /v1/connections/{id}/availability` exige sessão, verifica proprietário e estado `active` antes da consulta e lê somente evidências já coletadas pela Pluggy. Não inicia sincronização bancária. Acrescenta ao PostgreSQL uma observação por evidência e retorna somente o lote atual com produto, tipo de recurso quando conhecido, estado, fonte, instante UTC e motivo público conhecido; conexões de terceiros retornam `404`, conexões suspensas `409` sem chamada externa, falhas transitórias persistentes `503` com `Retry-After`, e falhas operacionais um `500` sanitizado. A resposta não inclui IDs Pluggy, mensagens ou payloads e usa `Cache-Control: no-store`; falhas não apagam observações anteriores nem são gravadas como disponibilidade.

Após provisionar o usuário e aplicar as migrações, envie JSON com exatamente `login` e `password`, ambos strings não vazias. O login tem até 128 caracteres, rejeita NUL e preserva maiúsculas e espaços, assim como a senha. O sucesso retorna `200`, `Cache-Control: no-store` e somente `access_token`, `token_type: "Bearer"` e `absolute_expires_at` em UTC, oito horas após o login. O servidor gera 32 bytes aleatórios em Base64URL e persiste somente o resumo SHA-256 do token, sem chave de assinatura. O token completo é entregue somente nessa resposta.

Senha incorreta, login desconhecido e usuário inativo retornam o mesmo `401 AUTHENTICATION_REQUIRED`, sem criar sessão. Entrada inválida retorna `422 VALIDATION_ERROR`; falhas de persistência ou verificação retornam `500 INTERNAL_ERROR`. Os erros usam o envelope comum e o mesmo identificador de correlação do cabeçalho `X-Request-ID`, sem credenciais ou material interno.

`fall.application.sessions.authenticate_session` recebe um token e retorna somente o UUID do proprietário quando a sessão está válida, ou `None` para autenticação recusada. O adaptador aceita somente o formato Base64URL canônico de 32 bytes emitido pelo servidor, sem padding. Token ausente ou malformado é recusado antes de consultar persistência; tokens desconhecidos ou adulterados, usuário inativo e sessão revogada também são recusados. Falhas de persistência continuam sendo erros operacionais seguros, distintos de uma credencial inválida.

O repositório valida a sessão e atualiza a atividade na mesma transação. Obtém os bloqueios da sessão e do usuário antes de consultar `Clock`, recusa os instantes iguais ou posteriores a 15 minutos da última atividade ou oito horas do login e avança somente `last_seen_at`, sem regressão ou alteração do prazo absoluto. Atividade repetida não prolonga o limite absoluto; após expirar, é necessário outro login com senha.

`fall.application.sessions.revoke_session` revoga somente a sessão válida apresentada e retorna `True` após persistir a revogação. Retorna `False` para token ausente, malformado, desconhecido ou sessão inelegível segundo os mesmos limites da validação. Falhas de infraestrutura são lançadas como erros operacionais seguros. Uma nova instância observa a revogação, e outras sessões continuam independentes.

Validação e revogação compartilham a seleção com bloqueios e elegibilidade temporal. Toque e revogação concorrentes são serializados por sessão: revogação persistida não é desfeita, atividade não regride e o prazo absoluto permanece imutável. O relógio é consultado após a espera pelos bloqueios; uma sessão que expirou nessa espera é recusada. Os testes observam contenção real em PostgreSQL e cobrem as duas ordens entre toque e revogação e atualizações concorrentes de atividade.

A API exige `Authorization: Bearer <token>` em todas as requisições HTTP, inclusive ao esquema e às interfaces de documentação habilitadas. Somente `GET /health` e `POST /v1/sessions` são públicos; métodos e caminhos alternativos não são exceções. A validação ocorre antes do roteamento, inclusive para recursos inexistentes e métodos não permitidos. Saúde e tentativas de login não renovam sessões existentes. Uma requisição autenticada, mesmo quando termina em erro de roteamento ou validação, renova a atividade; tokens recusados não a renovam. A ausência ou rejeição do token retorna `401` e `WWW-Authenticate: Bearer`, e falhas de infraestrutura preservam o erro seguro `500`.

Para consultar `/openapi.json`, envie o cabeçalho Bearer com um cliente HTTP; para usar `/docs` ou `/redoc`, o navegador e a requisição subsequente ao esquema também precisam enviar esse cabeçalho, por exemplo mediante um cliente ou proxy local configurado para isso. O esquema declara Bearer como segurança padrão, com exceções apenas para saúde e login. `GET /v1/me` retorna somente `user_id`; `DELETE /v1/sessions/current` revoga a sessão apresentada e retorna `204`. Não há refresh token.

## Provisionar o usuário

Depois de instalar as dependências e aplicar as migrações até `0003_pluggy_connections`, use o mesmo `FALL_ENVIRONMENT` e a URL PostgreSQL correspondente. Em um terminal interativo, execute o comando com seu login no lugar de `usuario-exemplo`.

```sh
uv run --locked fall-provision-user --login usuario-exemplo
```

Digite a senha e confirme nos dois prompts sem eco. O comando aceita somente o login como argumento e recusa entrada redirecionada ou leitura com eco. O PostgreSQL armazena o hash Argon2id com salt. O login diferencia maiúsculas e preserva espaços.

Uma execução bem-sucedida retorna código `0`. Uma senha vazia, confirmação divergente, falha operacional ou tentativa com login já reservado ou com um usuário ativo retorna `1` e uma mensagem segura. Uso inválido do comando retorna `2`. Uma tentativa em conflito conserva o registro existente.

## PostgreSQL local

O Compose fornece dois bancos distintos, acessíveis somente pelo loopback da máquina. As credenciais em `compose.yaml` servem exclusivamente para desenvolvimento e teste locais. O banco de desenvolvimento mantém um volume nomeado. A imagem PostgreSQL cria um volume anônimo para o banco de teste; para descartar seus dados sem tocar no volume de desenvolvimento, execute `docker compose --profile test rm -sfv postgres-test` e inicie o serviço novamente.

```sh
docker compose up -d --wait postgres-development
docker compose --profile test up -d --wait postgres-test
```

Defina a URL correspondente ao perfil antes de usar persistência. Em PowerShell:

```powershell
$env:FALL_ENVIRONMENT = "development"
$env:FALL_DEVELOPMENT_DATABASE_URL = "postgresql+psycopg://fall_local:fall_local_only@127.0.0.1:55432/fall_development"
```

Para teste, use `FALL_ENVIRONMENT=test` e `FALL_TEST_DATABASE_URL` apontando para `127.0.0.1:55433/fall_test`. Homologação e produção exigem, respectivamente, `FALL_STAGING_DATABASE_URL` e `FALL_PRODUCTION_DATABASE_URL` com valores providos fora do repositório. Se a URL do perfil selecionado estiver ausente ou inválida, a migração informa o nome da variável. Se o driver falhar ao abrir a conexão, o comando informa a operação que falhou sem repetir o diagnóstico bruto do driver. O SQLAlchemy oculta a senha na representação padrão da URL, mas pode exibir outros campos e opções. Evite registrar a URL inteira. [Referência do SQLAlchemy](https://docs.sqlalchemy.org/en/21/core/engines.html#sqlalchemy.engine.URL.render_as_string)

## Migrações

Alembic usa o perfil em `FALL_ENVIRONMENT` e a URL correspondente. A revisão `0001_baseline` registra o histórico inicial. A revisão `0002_access` cria `users` e `sessions`; `0003_pluggy_connections` cria as associações verificadas a itens Pluggy. Com o banco local de desenvolvimento ativo e suas variáveis definidas:

```sh
uv run --locked alembic upgrade head
uv run --locked alembic current
```

Para conferir reversão em um banco descartável, use `uv run --locked alembic downgrade 0001_baseline` e depois `uv run --locked alembic upgrade head`. O downgrade remove os dados de `pluggy_connections`, `sessions` e `users` junto com suas tabelas. Os testes usam bancos temporários no servidor de teste e cobrem reversão, reaplicação, integridade e criação concorrente de usuários e associações. Em PowerShell:

```powershell
$env:FALL_ENVIRONMENT = "test"
$env:FALL_TEST_DATABASE_URL = "postgresql+psycopg://fall_local:fall_local_only@127.0.0.1:55433/fall_test"
uv run --locked pytest tests/test_migrations.py tests/test_access_persistence.py tests/test_connection_persistence.py
```

Novas revisões podem ser criadas com `uv run --locked alembic revision -m "descrição"`; o template fornece `upgrade` e `downgrade` para edição e revisão. A configuração não fornece metadados de entidades nem geração automática de tabelas neste estágio. A resolução do diretório de migrações usa a localização do `alembic.ini`.

Selecionar um ambiente escolhe sua variável de URL, mas ainda não comprova a identidade do servidor alcançado. A verificação independente de servidor, banco e papel, com bloqueio de divergências antes de migrar, está prevista no Módulo 14. A primeira migração de homologação ou produção depende dessa proteção, ainda não implementada nesta base.

## Portas e convenções de dados

`application/ports.py` define os contratos `Repository[Key, Entity]` (`get` e `save`) e `Clock` (`now`). Casos de uso recebem essas dependências; os testes demonstram a substituição por repositório em memória e relógio fixo. `save` não promete commit: a coordenação transacional será definida com os primeiros casos de uso persistentes. Repositórios de cada módulo acrescentarão operações e escopo de proprietário conforme suas entidades. `integrations/clock.py` implementa o relógio do sistema em UTC.

- Dinheiro usa `Money` com `Decimal` finito e `Currency` ISO 4217. Construa `Decimal` a partir de texto (`Decimal("0.10")`), nunca a partir de `float`; o tipo não consegue recuperar a origem de um Decimal já construído. `Money` rejeita float e valores não finitos. A lista de moedas vem de `iso4217`, com versão registrada no lockfile; atualizar essa dependência exige revisar mudanças da lista. Não há conversão cambial nem soma automática entre moedas.
- `persistence/types.py` fornece `DecimalAmount` como `NUMERIC` sem escala global, preservando os decimais enviados; `CurrencyCode` armazena o código ISO de três letras. Precisão, escala, arredondamento e limites próprios de cada recurso serão definidos nos respectivos módulos. O contexto de operações de `Decimal` deve comportar a precisão do cálculo; não foi imposta uma política global de arredondamento.
- `UTCInstant` usa `TIMESTAMP WITH TIME ZONE`, exige um datetime com fuso e normaliza escrita e leitura para UTC, inclusive se a sessão PostgreSQL usar outro fuso. PostgreSQL preserva o instante; o fuso original não é retido nessa coluna. Datas da fonte que representem somente uma data permanecem distintas de instantes de coleta.
- `as_utc` e `in_sao_paulo` exigem instantes com fuso explícito. `sao_paulo_to_utc` interpreta um horário local sem fuso em `America/Sao_Paulo`, incluindo regras históricas. Horários inexistentes no início do horário de verão são rejeitados; horários ambíguos no retorno exigem `fold=0` (primeira ocorrência) ou `fold=1` (segunda). A política do agendador ficará no módulo correspondente. `tzdata` garante disponibilidade da base IANA no Windows.

Essas convenções não criam tabelas financeiras ou de sessão. Os testes de PostgreSQL usam tabelas sintéticas somente em bancos temporários exclusivos, removidos ao terminar.

Referências: [tipos personalizados do SQLAlchemy](https://docs.sqlalchemy.org/en/20/core/custom_types.html), [moedas ISO 4217](https://pypi.org/project/iso4217/), [zoneinfo do Python](https://docs.python.org/3/library/zoneinfo.html).

## Executar API e worker

Em PowerShell:

```powershell
$env:FALL_ENVIRONMENT = "development"
```

Em shells POSIX:

```sh
export FALL_ENVIRONMENT=development
```

Para executar em outro perfil, substitua o valor antes de iniciar o processo. Use terminais separados para a API e o worker:

```sh
uv run --locked uvicorn fall.api.main:create_app --factory --no-access-log --host 127.0.0.1 --port 8000
uv run --locked fall-worker
```

A API de desenvolvimento expõe o esquema autenticado em `http://127.0.0.1:8000/openapi.json`. O worker permanece ativo sem tarefas registradas; encerre os processos com `Ctrl+C`.

### Reproduzir o acesso em banco descartável

Em uma cópia limpa, instale pelo lock e inicie somente o banco de teste do Compose. No PowerShell, na raiz do repositório:

```powershell
uv sync --locked
docker compose --profile test up -d --wait postgres-test
$env:FALL_ENVIRONMENT = "test"
$env:FALL_TEST_DATABASE_URL = "postgresql+psycopg://fall_local:fall_local_only@127.0.0.1:55433/fall_test"
uv run --locked alembic upgrade head
uv run --locked alembic downgrade base
uv run --locked alembic upgrade head
uv run --locked alembic current
uv run --locked fall-provision-user --login usuario-exemplo
```

Confirme `0003_pluggy_connections (head)` antes do provisionamento. O `downgrade base` remove as tabelas e os dados de acesso/conexão; execute este ciclo somente no banco descartável. O provisionamento pede senha e confirmação sem eco. Para iniciar a API e o worker em terminais separados, defina `FALL_ENVIRONMENT=test` em ambos e `FALL_TEST_DATABASE_URL` no terminal da API, depois use os comandos da seção anterior. O worker não exige a URL nem uma sessão humana para iniciar.

No terceiro terminal PowerShell, use o cliente HTTP abaixo. `Get-Credential` pede a senha sem colocá-la na linha de comando; as variáveis que contêm a senha e o token não são impressas. Substitua o login de exemplo pelo usado no provisionamento.

```powershell
$baseUrl = "http://127.0.0.1:8000"
$credential = Get-Credential -UserName usuario-exemplo
$loginBody = @{
    login = $credential.UserName
    password = $credential.GetNetworkCredential().Password
} | ConvertTo-Json
$grant = Invoke-RestMethod "$baseUrl/v1/sessions" -Method Post -ContentType "application/json" -Body $loginBody
Remove-Variable credential, loginBody
$headers = @{ Authorization = "Bearer $($grant.access_token)" }
Invoke-RestMethod "$baseUrl/v1/me" -Headers $headers
$logout = Invoke-WebRequest "$baseUrl/v1/sessions/current" -Method Delete -Headers $headers
$logout.StatusCode
$rejected = Invoke-WebRequest "$baseUrl/v1/me" -Headers $headers -SkipHttpErrorCheck
$rejected.StatusCode
Remove-Variable grant, headers
```

O login retorna `200` com `access_token`, `token_type` e `absolute_expires_at`; `/me` retorna `200` e apenas `user_id`; logout retorna `204`; a tentativa com o token revogado retorna `401 AUTHENTICATION_REQUIRED`. O token só é entregue na resposta de login. `GET /health` e `POST /v1/sessions` são as únicas operações públicas; a documentação habilitada também exige Bearer. Cada requisição autenticada válida renova somente a janela de inatividade de 15 minutos. A sessão termina no limite de oito horas desde o login, mesmo com atividade, e não há refresh token. Após expiração, entre novamente com senha. `[A DEFINIR: recuperação de conta e política de MFA]`.

`GET /health` é público nos quatro perfis e responde `200` com `{"status":"ok"}`. O resultado indica que o processo da API responde a requisições.

A API e o worker emitem logs operacionais JSON em `stderr`. Os campos comuns são `timestamp` em UTC, `level`, `component` e `event`. Eventos de inicialização incluem o nome do perfil. Mensagens de bibliotecas são representadas pelo evento `runtime_event` com seu nível. A saída omite texto livre, argumentos, cabeçalhos, URLs, corpos e tracebacks. Falhas de configuração na inicialização exibem a mensagem segura do validador.

O log de acesso do Uvicorn e a telemetria nativa do FastAPI ficam desabilitados para evitar a captura do caminho bruto, de parâmetros de consulta e de detalhes de exceções. Consulte a [configuração de logging do Uvicorn](https://uvicorn.dev/settings/#logging) e a [configuração de telemetria do FastAPI](https://fastapi.tiangolo.com/advanced/opentelemetry/#choose-what-to-record).

A API gera um identificador opaco para cada requisição HTTP e o devolve em `X-Request-ID`. Procure esse valor como `request_id` no evento `request_finished`, que registra o status HTTP quando há resposta. O worker registra o `run_id` da execução em `worker_started` e, se ela falhar, usa o mesmo ID em `worker_failed`. O contexto `worker_execution()` permite que cada tarefa abra uma execução com seu próprio ID.

## Erros HTTP

As respostas de erro da API incluem `error.code`, `error.message`, `error.request_id` e `error.retryable`. O identificador coincide com o cabeçalho `X-Request-ID`. Entradas inválidas recebem `422 VALIDATION_ERROR`. Falhas inesperadas, inclusive de validação da saída da API, recebem `500 INTERNAL_ERROR`. As mensagens são fixas e omitem o conteúdo recebido e os detalhes da exceção. [Tratamento de erros do FastAPI](https://fastapi.tiangolo.com/tutorial/handling-errors/)

`429 RATE_LIMITED` e `503 SERVICE_UNAVAILABLE` sinalizam que uma nova tentativa pode funcionar. Repetir a operação deve respeitar o cabeçalho `Retry-After`, quando presente, e as garantias de idempotência da rota. Um `500 INTERNAL_ERROR` genérico mantém `retryable` como `false`. A API preserva `WWW-Authenticate` em `401` e `Allow` em `405`.

## Testes

Selecione o perfil de teste e execute a suíte:

```powershell
$env:FALL_ENVIRONMENT = "test"
```

Ou, em shells POSIX:

```sh
export FALL_ENVIRONMENT=test
```

```sh
uv run --locked pytest
```

Para o aceite integrado, inicie `postgres-test`, configure `FALL_TEST_DATABASE_URL` e execute `uv run --locked pytest -rs`. Confira o resumo: testes de banco ignorados não comprovam o aceite.

Os testes de configuração, API, worker, portas e convenções de domínio rodam sem PostgreSQL. Os testes de migrações e de roundtrip dos tipos exigem o serviço `postgres-test` ativo e `FALL_TEST_DATABASE_URL` definida como no exemplo acima; sem essa variável, esses testes são marcados como ignorados. Uma URL definida com banco indisponível causa falha. O usuário do banco de teste precisa de permissão para criar e remover bancos temporários (disponível no Compose local). Nenhum teste depende de contas bancárias ou dados financeiros reais.

### Validação integrada da plataforma

1. Em uma cópia limpa, instale as dependências com `uv sync --locked`. Inicie um PostgreSQL de teste isolado e configure `FALL_ENVIRONMENT=test` e `FALL_TEST_DATABASE_URL`.
2. Em um banco descartável, execute `alembic upgrade head`, `alembic downgrade base` e `alembic upgrade head` pelo `uv run --locked`. Confirme a revisão com `uv run --locked alembic current`.
3. Inicie a API e o worker com os comandos acima. Confirme o evento `worker_started` com `run_id`, o `200` em `/health` e o `401` sem sessão em `/v1/inexistente`; com sessão válida, confirme o `404`. Compare o `request_id` do erro com o cabeçalho `X-Request-ID` e com o evento `request_finished` da API.
4. Em um processo separado, confirme que a API e o worker recusam um perfil inválido e que o Alembic recusa a URL obrigatória ausente. Use valores sintéticos para verificar que o diagnóstico omite o valor fornecido.
5. Execute `uv run --locked pytest -rs` com o banco de teste configurado. O aceite integrado exige que os testes de PostgreSQL sejam executados.

## Organização

`backend/fall/api` contém o transporte HTTP; `worker` contém o processo de trabalho; `application` contém portas e receberá casos de uso; `domain` contém convenções monetárias e temporais independentes de frameworks; `integrations` contém o relógio do sistema; `persistence` contém a configuração PostgreSQL, os tipos e as migrações. API e worker carregam os mesmos perfis em `backend/fall/config.py`. Os próximos tickets acrescentam serviços de aplicação compartilhados, entidades e segurança sem duplicar regras entre processos.

## Executar o hook manual da planilha

O comando de execução única `uv run --locked fall-sheet-hook` publica apenas transações `POSTED` em BRL de contas `BANK` para `Lançamentos`. Ele usa `GET /v2/transactions` com cursor, não inicia sincronização bancária e escreve somente A:B e D:F entre as linhas 4 e 203. A escrita usa uma única requisição atômica `spreadsheets.batchUpdate`, atualizando somente `userEnteredValue`; formatação e colunas manuais ficam preservadas. Empréstimos usam o comando próprio descrito abaixo; investimentos serão acrescentados em ticket próprio.

Configure no ambiente do processo as credenciais `FALL_PLUGGY_CLIENT_ID` e `FALL_PLUGGY_CLIENT_SECRET`, o `FALL_PLUGGY_ITEM_ID`, `FALL_SHEETS_SPREADSHEET_ID`, `FALL_GOOGLE_SERVICE_ACCOUNT_FILE` e `FALL_SHEETS_HOOK_STATE_FILE`. O arquivo JSON da conta de serviço e o estado local devem ficar fora do repositório, em diretórios protegidos e persistentes. Compartilhe a planilha somente com a conta de serviço. A configuração precisa usar o mesmo item e documento durante a execução; para trocar algum deles, use outro arquivo de estado e faça nova conciliação.

`FALL_SHEETS_TRANSACTIONS_FROM_DATE` permite selecionar lançamentos a partir de uma data inclusiva em `AAAA-MM-DD`, pelo dia civil de `America/Sao_Paulo`. Sem valor, o hook mantém a seleção de todo o histórico elegível. O corte é fixo e não afeta os saldos de empréstimos/investimentos. O estado de lançamentos datado usa versão 3, vinculada à data escolhida; alterar/remover o corte ou reutilizar estado sem corte exige conciliação. Comandos individual, conjunto e checagens usam a mesma vinculação.

Na primeira execução, faça backup da planilha e do estado operacional, confirme os cabeçalhos no Google Sheets e concilie os registros existentes. Só então defina `FALL_SHEETS_INITIAL_RECONCILIATION_CONFIRMED=true`; depois da primeira execução bem-sucedida, remova a variável ou volte-a para `false`. O estado guarda IDs de origem e números de linha, grava atomicamente antes do envio e permite repetir a operação na mesma linha. Logs contêm `run_id`, contagens e duração, sem IDs Pluggy, credenciais, descrições, datas ou valores.

O estado versão 2 também guarda hashes dos campos publicados, sem seu conteúdo, e distingue o último envio confirmado do envio pendente. Antes de publicar, o hook confere todas as linhas geridas e interrompe em alteração, deslocamento ou cópia fora das posições reservadas; C/G:H continuam manuais. A leitura inclui as linhas abaixo de 203 para detectar registros deslocados, mas a escrita permanece limitada a 4–203. Estados versão 1 são recusados: preserve o arquivo e concilie antes de migrá-lo; apagar o estado e confirmar novamente pode duplicar lançamentos. IDs distintos com os mesmos cinco campos publicados mantêm linhas próprias: conteúdo igual não deduplica identidades. Cada hash pode ocupar somente as posições associadas às identidades no estado. Uma troca entre linhas com conteúdo gerido exatamente igual não é observável sem identidade na planilha. Execute sem edições, ordenações ou inserções simultâneas em `Lançamentos`: a conferência final detecta mudanças durante a coleta, mas a API não oferece comparação condicional de células no `batchUpdate`.

### Publicar empréstimos

`uv run --locked fall-sheet-loans` lê os empréstimos do mesmo item e publica somente A:D e G das linhas 5–16 de `Dívidas e investimentos`. Juros, parcela mensal, prioridade, status e observação ficam manuais. O vencimento é a data civil final do contrato, sem conversão para data de próxima parcela. Saldo atual desconhecido e moeda diferente de BRL não são publicados; ausência de saldo nunca vira zero. Valor contratado e vencimento ausentes ficam vazios em linha nova e preservam o valor anterior em linha gerida.

Configure `FALL_LOANS_HOOK_STATE_FILE` com um arquivo persistente próprio, fora do Git; o estado rejeita troca de área, item ou documento e mantém os mesmos hashes e proteção contra conflitos dos lançamentos. Antes da primeira execução de empréstimos, faça backup e conciliação dessa seção e confirme `FALL_SHEETS_INITIAL_RECONCILIATION_CONFIRMED=true`; remova a confirmação após o sucesso. Não apague o estado para contornar conflitos. A execução requer a mesma janela sem edições simultâneas, agora na seção de dívidas.

A API de empréstimos não identifica diretamente a instituição credora. Configure `FALL_LOANS_CREDITORS_FILE` com um JSON protegido fora do Git: objeto com `item_id` correspondente ao item e lista `creditors`. Cada entrada contém `loan_id`, `creditor` (nome da instituição), `source_reference` (referência operacional à evidência consultada na origem) e `confirmed: true`. IDs e nomes reais são preenchidos somente nesse arquivo local; não copie contratos, saldos, tokens ou credenciais para ele. Confirme cada empréstimo individualmente, inclusive em conexões diretas. O nome do proxy/agregador não é usado como credor. Um empréstimo sem confirmação é omitido e contado em `skipped_loans`; o hook preserva sua linha anterior quando existir.

Os cabeçalhos A4:J4 são conferidos antes do envio. Linha manual com o mesmo produto e credor interrompe a operação para conciliação; o hook não assume que se trata da mesma dívida. O comando usa o mesmo publicador de integridade dos lançamentos e faz uma única escrita atômica com field mask `userEnteredValue`. Falha ou conflito não altera juros, parcela, status, investimentos, `Painel` ou `Futuro`. [Contrato de empréstimos Pluggy](https://docs.pluggy.ai/en/docs/products/loans) e [endpoint de listagem](https://docs.pluggy.ai/en/reference/loan/loans-list).

### Publicar investimentos

`uv run --locked fall-sheet-investments` percorre `GET /v2/investments` por cursor e agrupa posições `ACTIVE` em BRL por Classe + Instituição. Escreve somente A:D das linhas 24–35 de `Dívidas e investimentos`, após conferir A23:G23. Aporte mensal, liquidez e objetivo permanecem manuais. O comando não lê transações de investimento nem força sincronização bancária. [Paginação oficial](https://docs.pluggy.ai/en/reference/investment/investments-list-by-cursor) e [campos e tipos Pluggy](https://docs.pluggy.ai/en/docs/products/investments).

Configure `FALL_INVESTMENTS_HOOK_STATE_FILE` com estado persistente próprio, fora do Git. Quando `investment.institution.name` estiver ausente, configure `FALL_INVESTMENTS_INSTITUTIONS_FILE` com JSON protegido: objeto com `item_id` e lista `institutions`, cujas entradas têm `investment_id`, `institution`, `source_reference` e `confirmed: true`. O arquivo é opcional quando todas as posições já têm instituição na fonte. Não incluir saldos, contratos ou credenciais. A confirmação é por posição, inclusive para conexões diretas; o hook não usa automaticamente `item.connector.name`, pois não pode provar que esse nome representa a custodiante em um proxy/agregador.

Somente as combinações de tipo/subtipo do mapeamento vigente são publicadas. Classe, moeda, estado ou instituição sem confirmação segura interrompem a execução. Posições conhecidas como `PENDING`, `TOTAL_WITHDRAWAL` ou de outra moeda ficam fora do resumo. Os totais usam `Decimal`: C soma `amountOriginal` e D soma o saldo líquido `balance`, sem usar o valor bruto `amount` como substituto. Se algum original estiver ausente, C fica vazio em grupo novo ou preserva o último C válido; `incomplete_groups` sinaliza incompletude. Grupo novo com saldo incompleto é omitido e contado; grupo já gerido que esteja incompleto ou ausente interrompe a execução, mantendo a publicação anterior e exigindo conciliação. Ausência não vira zero e o hook não apaga grupos automaticamente após resgate.

O estado registra IDs das posições e datas de referência, além da identidade do grupo, linha e hashes confirmado/pendente. O vínculo histórico dos IDs é preservado mesmo após a posição sair do conjunto ativo. Não registra nomes dos ativos ou valores financeiros. Mover uma posição já gerida para outra Classe/Instituição exige conciliação antes de publicar, inclusive quando o novo grupo está incompleto, para impedir duplicação entre grupos. Linha manual com mesma Classe/Instituição também interrompe a operação. Aplicam-se backup, conciliação inicial, confirmação de primeira publicação e janela sem edição simultânea dessa seção, como nos outros comandos. Remova a confirmação inicial após sucesso; preserve o estado em caso de conflito.

### Operação diária e recuperação

`uv run --locked fall-sheet-check --local` valida os arquivos e a configuração sem rede; `uv run --locked fall-sheet-check` também confere disponibilidade Pluggy, cabeçalhos e integridade das linhas, sem escrita financeira. `uv run --locked fall-sheet-run` executa sequencialmente as áreas de `FALL_SHEETS_AREAS` (padrão: `bank_transactions,loans,investments`), com validação de todos os destinos antes da primeira publicação. Selecione somente produtos com cobertura real confirmada. Os comandos individuais continuam disponíveis, com a mesma checagem de disponibilidade e limites de retry/lock, mas não atualizam o registro da execução conjunta.

Configure `FALL_SHEETS_RUN_STATE_FILE` com JSON privado separado de todos os estados/segredos, inclusive ao executar os comandos individuais. Ele registra a execução conjunta atual, a anterior e a última íntegra, além de área em publicação, áreas concluídas, contagens e horários operacionais. O arquivo derivado com sufixo `.retry` guarda o prazo de retomada compartilhado por todos os comandos, com lock próprio; o check conectado também preserva esse prazo, sem alterar o resultado financeiro anterior. O lote é atômico por área; uma falha entre áreas é registrada como parcial, sem afirmar que o documento inteiro foi atualizado. Incompletude conservadora produz saída 2 e preserva a última execução íntegra. Interrupções deixam `running` no disco e são identificadas como interrompidas quando o lock é adquirido novamente. Retome com os mesmos arquivos; não apague estados para contornar falhas.

Locks têm limite de espera (`FALL_SHEETS_LOCK_TIMEOUT_SECONDS`, padrão 30). Cada adaptador faz no máximo três tentativas transitórias, com jitter local 0–30/0–60 e respeito a `Retry-After` maior. Uma espera acima de `FALL_SHEETS_RETRY_WAIT_LIMIT_SECONDS` (padrão 60) interrompe a execução para retomada posterior, sem truncar o prazo do provedor. Erros permanentes não recebem retry cego e não há retry externo da execução inteira.

Se a última tentativa ainda trouxer `Retry-After`, o prazo é preservado na barreira compartilhada sem fazer outra chamada ou dormir após esgotar as tentativas. Isso também vale para a falha transitória final da Pluggy. A autenticação Google usa transporte próprio sem retries automáticos e sem redirecionamentos, com timeout de 20 segundos; falhas transitórias do token voltam para a mesma política do adaptador, impedindo retries internos adicionais do SDK OAuth. Assinatura, token e validade das credenciais continuam sob responsabilidade da biblioteca Google.

A agenda preparada é VPS Linux, diariamente às 18h `America/Sao_Paulo`. As unidades estão em `ops/systemd/`; a configuração de servidor está em `ops/sheets.env.example`. O [runbook operacional](ops/sheets-runbook.md) cobre instalação, permissões, validação, backup pareado da planilha e estados, recuperação e aceite real. O timer ainda precisa ser validado e habilitado na VPS após H0; os arquivos preparados não comprovam publicação ou restauração reais.
