# Operação do hook na VPS Linux

O serviço usa `/opt/fall`, usuário/grupo `fall`, segredos e confirmações em `/etc/fall` e estado privado em `/var/lib/fall`. Configure caminhos reais nesses diretórios, fora do checkout Git. Os arquivos aqui são artefatos de execução; os tickets e planos continuam fora do repositório.

## Preparação

1. Instale o checkout revisado em `/opt/fall` e prepare o ambiente com `uv sync --locked`. O serviço executa o binário instalado da venv; não instala dependências durante a agenda. Crie o usuário de serviço `fall` sem login e o grupo correspondente antes de instalar a unidade.
2. Crie `/etc/fall` com permissão 0750 e dono root/grupo fall. Copie `ops/sheets.env.example` para `/etc/fall/sheets.env` e preencha os valores reais somente na VPS. Proteja o arquivo como root, 0600; systemd lê esse arquivo e transmite as variáveis ao processo. A chave Google e os arquivos de confirmações devem ser root:fall, 0640, sem acesso público.
3. Crie `/var/lib/fall` como fall:fall, 0700. Cada área usa seu próprio JSON; nenhum estado, lock ou registro de execução pode apontar para uma credencial ou confirmação. O registro comum `FALL_SHEETS_RUN_STATE_FILE` também é obrigatório nos comandos individuais; seu arquivo derivado `.retry` e respectivo lock compartilham o prazo de retomada entre todas as entradas. `FALL_SHEETS_AREAS` seleciona explicitamente os produtos disponíveis para o item; valores aceitos: `bank_transactions`, `loans`, `investments`. Use a mesma ordem e arquivos em todas as reexecuções.
4. Compartilhe apenas o documento de destino com a conta de serviço. Confirme consentimento/coleta dos produtos escolhidos. Não ative o timer antes de conferir a prontidão conectada e concluir uma publicação manual real acompanhada de reexecução idempotente.

## Checagem e primeira publicação

Para limitar a carga inicial de lançamentos, configure `FALL_SHEETS_TRANSACTIONS_FROM_DATE` em `AAAA-MM-DD`. A data é inclusiva e usa o dia civil de Brasília da transação, como a coluna Data. O corte é fixo, aplica-se aos comandos individual e conjunto e não altera empréstimos ou investimentos. Variável vazia mantém o histórico integral. Confira a quantidade selecionada, a capacidade e os registros manuais antes da primeira carga.

O estado de lançamentos com data inicial usa versão 3 e guarda o corte. Alterar ou remover essa configuração depois da primeira reserva/publicação interrompe a operação; um estado antigo sem corte também não é adotado silenciosamente. Preserve planilha e estados e concilie antes de migrar o período. Código anterior sem suporte ao corte rejeita o estado de versão 3. Estados sem corte e das outras áreas continuam em versão 2.

Execute os comandos com o mesmo usuário, diretório e variáveis do serviço, carregando-as por meio seguro na sessão administrativa, sem registrar valores ou passá-los em argumentos. Evite exibir o ambiente do processo ou publicar o JSON do estado em tickets.

```sh
/opt/fall/.venv/bin/fall-sheet-check --local
/opt/fall/.venv/bin/fall-sheet-check
/opt/fall/.venv/bin/fall-sheet-run
```

O check local não usa rede: valida configuração, chave Google, caminhos, registro operacional e estados. Pode criar diretórios/locks, mas não altera JSON de estado nem células; informa tempo restante se já houver prazo de retomada. O check conectado consulta disponibilidade, cabeçalhos e conteúdo necessário à integridade, sem publicar dados financeiros; se o provedor pedir espera longa, persiste apenas essa barreira operacional compartilhada, preservando os resultados financeiros anteriores. A primeira publicação exige confirmação de backup e conciliação também para uma área cujo estado ainda não exista. Sem confirmação, o check aponta a pendência; não use a variável para dispensar a conferência humana.

O comando conjunto valida todos os produtos selecionados e os destinos antes da primeira escrita. Produto não fornecido, não coletado, pendente ou com falha impede a publicação e é distinguido no campo sanitizado `availability_state`. Escolha áreas com base na cobertura real; lista vazia de dados não comprova ausência de produto. Não se inicia Widget, consentimento novo ou sincronização bancária forçada.

Um recurso Open Finance declarado `AVAILABLE` informa o inventário autorizado; a prontidão ainda exige evidência de coleta concluída do produto. Quando essa evidência existe, o inventário declarado não a invalida. Recursos indisponíveis, estados desconhecidos, falhas e pendências de autorização continuam bloqueando a área. Avisos negativos de produto são preservados mesmo quando o item também informa coleta concluída.

As áreas são publicadas sequencialmente, cada uma com seu próprio lote atômico; não há transação única entre todas as áreas. `run.json` registra área em publicação, áreas concluídas, contagens, horários e a última execução íntegra. Resultado `partial` indica que alguma área foi publicada ou que o resultado de um envio pode ser desconhecido. `incomplete` indica campos incompletos/omissões conservadoras, sem substituir a última execução íntegra. Saídas: 0 para conclusão íntegra/check aprovado; 1 para falha; 2 para execução com incompletude. `running` deixado no disco após encerramento do processo não comprova sucesso; a próxima execução registra o anterior como interrompido.

Depois da primeira execução bem-sucedida e conferida, retire `FALL_SHEETS_INITIAL_RECONCILIATION_CONFIRMED` ou defina `false`. Reexecute com os mesmos estados e confirme no destino real que não houve duplicação e que classificações, fórmulas e formatação permaneceram intactas. O check não cria nem testa falhas artificiais. A publicação real só fica validada depois da conferência humana.

## Agenda

Copie os arquivos de `ops/systemd/` para `/etc/systemd/system/`. Na própria VPS, valide a versão instalada do systemd e os caminhos:

```sh
sudo systemd-analyze verify /etc/systemd/system/fall-sheets.service /etc/systemd/system/fall-sheets.timer
systemd-analyze calendar '*-*-* 18:00:00 America/Sao_Paulo'
sudo systemctl daemon-reload
```

Após o aceite manual da execução real, ative a agenda:

```sh
sudo systemctl enable --now fall-sheets.timer
systemctl list-timers fall-sheets.timer
```

O timer executa diariamente às 18h de Brasília, independentemente do fuso padrão da VPS. Não recupera automaticamente horários perdidos quando a VPS estava desligada (`Persistent=false`); uma execução perdida requer retomada manual ou aguardar o dia seguinte. Não há restart automático. O serviço tem limite de 15 minutos; ajuste esse orçamento apenas após medir a execução real. A interrupção pelo supervisor deixa a execução não concluída identificável no registro.

Mantenha a área da planilha sem edições, ordenações ou inserções durante a janela de execução. A segunda leitura detecta mudanças durante a coleta, mas Sheets não oferece comparação condicional de células no lote atual. Um mesmo serviço já ativo não recebe nova instância pelo timer; os locks também limitam concorrência entre invocações manuais.

## Falha e retomada

Transações com IDs distintos podem ter campos publicados idênticos. Cada identidade mantém sua própria linha no estado; hashes iguais são permitidos somente nas posições reservadas a essas identidades. A conferência individual de cada linha e a recusa de cópias fora dessas posições continuam ativas. Sem identidade na planilha, uma troca entre linhas de conteúdo gerido exatamente igual não é observável; mantenha a janela sem ordenações ou edições e concilie antes de alterar suas posições.

Confira `systemctl status fall-sheets.service` e `journalctl -u fall-sheets.service`. Os logs mostram execução, área, contagens e categoria sanitizada; não devem mostrar IDs Pluggy, caminhos reais, descrições ou valores financeiros. O registro local é privado e não deve ser copiado para o Git.

- Falha transitória: cada chamada Pluggy/Sheets tem no máximo três tentativas, sem retry externo da execução inteira. Jitter local de 0–30 e 0–60 segundos; `Retry-After` maior prevalece. Uma espera acima de `FALL_SHEETS_RETRY_WAIT_LIMIT_SECONDS` é adiada: não se reduz o prazo do provedor nem se mantém o serviço dormindo indefinidamente. O prazo recebido na última tentativa também é preservado, sem uma quarta chamada. Isso inclui autenticação Google, cujo transporte não faz retries próprios nem deixa erros transitórios acionarem o loop OAuth interno. O prazo fica no arquivo `.retry`, com identificação do item/documento; check conectado, execução conjunta e comandos individuais consultam a mesma barreira antes de acessar serviços. `retry_after_seconds` nos logs informa a espera restante. O check local continua disponível sem rede. Preserve esse arquivo no conjunto de backup; não o apague para antecipar uma tentativa.
- Erro de autorização, configuração, consentimento ou recurso não fornecido: corrija a causa antes de repetir. Não renove consentimento nem associe item novo por automação implícita.
- Timeout/resposta perdida: preserve os estados e execute novamente o comando conjunto, na janela sem edições. As reservas e hashes identificam os resultados possíveis e reutilizam a mesma linha. Fonte alterada durante envio pendente pode exigir conciliação.
- Conflito, deslocamento ou grupo perdido: suspenda a agenda e concilie com o responsável. Não apague o estado, não edite IDs e não substitua uma linha manual para forçar sucesso.
- Estado/registro ilegível ou sem permissão: preserve os arquivos e a planilha; não recrie estado vazio sobre dados já publicados. O registro de execução não substitui o estado de identidade de cada área.

## Backup e recuperação

1. Suspenda primeiro o timer (`systemctl stop fall-sheets.timer`) e aguarde a execução em andamento terminar antes de capturar/restaurar uma cópia. Confirme que não há comandos manuais em execução nem edições na planilha. Se precisar interromper o serviço com `systemctl stop fall-sheets.service`, o pedido já enviado ao Sheets ainda pode estar em processamento: confira o resultado e conclua uma retomada com os mesmos estados antes de capturar o ponto de backup ou restaurar arquivos. Não substitua arquivos enquanto houver processo que mantenha seus locks ou envio com resultado desconhecido.
2. No documento Google original, nomeie a versão atual no histórico e faça uma cópia de segurança. Registre privadamente o ponto de recuperação e o correspondente conjunto de estados. Na primeira carga, registre explicitamente quais arquivos ainda não existiam. Não publique o ID da cópia nem seus valores em tickets.
3. Faça cópia criptografada do diretório de estados e das confirmações necessárias, fora da VPS. Se usar GnuPG, comprima por pipe e use cifragem simétrica com senha solicitada interativamente, sem senha em argumentos ou arquivo de projeto. O conteúdo financeiro da cópia da planilha também precisa de proteção e acesso restrito. Retenção, armazenamento externo e guarda da chave precisam ser definidos pelo responsável antes de produção.
4. Para restaurar, preserve antes o conjunto atual e mantenha os processos parados. Restaure no documento original a versão do mesmo ponto de recuperação e os JSON correspondentes; mantenha o mesmo ID de documento, item e configuração. Uma cópia com novo ID não aceita silenciosamente os estados antigos. Confira a lista do arquivo de backup antes de extrair e restaure somente os arquivos esperados, com dono fall:fall e permissão 0600, sem alterar locks mantidos por processos.
5. Rode check local, check conectado e uma execução manual idempotente. Confira a planilha real, áreas manuais, fórmulas e contagens antes de reativar o timer. Não considere uma restauração demonstrada apenas porque há um arquivo de backup.

## Evidências para aceite

### Backup semanal no computador Windows

`ops/backup_local.py --config <JSON privado>` captura a planilha diretamente no computador local e mantém os locks da VPS durante toda a captura dos estados correspondentes. O JSON privado informa caminhos absolutos `destination` (pasta de backups existente), `age`, `recipient`, `recovery_key`, `google_credentials`, `ssh`, `ssh_key`, `known_hosts` e o destino SSH `ssh_target`. Não coloque esse JSON no Git. A conta SSH precisa do acesso administrativo já autorizado para ler os arquivos protegidos da VPS, sem prompt de senha; o script não cria permissões novas.

O snapshot integral do Sheets não passa pela VPS. Planilha e configuração/estados são cifrados antes de gravar no computador local e a decifragem/hashes são conferidos em memória. Um ponto só recebe prefixo `weekly-` após as verificações; `incomplete-` indica captura não concluída, que deve ser preservada para diagnóstico e não usada como recuperação. Cada manifesto liga os estados ao hash da cópia cifrada da planilha. Não há exclusão automática de pontos. Captura é recusada durante execução com journal não concluído; repetir depois de conferir/retomar o hook, preservando os estados.

Com os arquivos privados configurados, execute uma captura real e confira a saída `status=completed` antes de registrar a agenda. `ops/install-backup-task.ps1 -PythonPath <python da venv> -ConfigPath <JSON privado> -ValidateOnly` prepara e confere a definição sem registrá-la. Após aprovação, execute sem `-ValidateOnly`: cria `Fall-BackupWeekly` aos domingos, 20h de Brasília, sem substituir tarefa existente. O computador deve estar no fuso Brasília, ligado, com rede e usuário conectado; não é uma tarefa que executa na VPS. `StartWhenAvailable` permite executar uma ocorrência perdida quando o computador/usuário voltarem a estar disponíveis. São previstas até três retomadas com intervalo de 15 minutos; execuções simultâneas da tarefa são ignoradas. O processo tem limite de dez minutos; uma captura interrompida não recebe marca de conclusão.

Confira `Get-ScheduledTaskInfo -TaskName Fall-BackupWeekly` e os arquivos `result.json`/`SHA256SUMS.txt` do último ponto concluído. A conferência criptográfica não equivale a uma restauração operacional: o snapshot JSON não é payload direto de atualização do Sheets. Para recuperar esse ponto, preserve o conjunto atual e restaure documento e estados correspondentes pelo procedimento de recuperação; não aplique o JSON bruto como uma requisição de escrita. Preserve chave de recuperação e pontos anteriores. Mudança do caminho do checkout, Python ou arquivos privados exige atualizar e revalidar a tarefa. Evite editar/ordenar a planilha durante a captura; o lock protege a execução do hook, não edições humanas no Sheets.

Referências: [Microsoft: configuração da tarefa e StartWhenAvailable](https://learn.microsoft.com/en-us/powershell/module/scheduledtasks/new-scheduledtasksettingsset), [Microsoft: usuário e logon interativo](https://learn.microsoft.com/en-us/powershell/module/scheduledtasks/new-scheduledtaskprincipal).

Antes de declarar a etapa da planilha finalizada, registre sem dados financeiros: item e destino configurados no ambiente protegido; produtos disponíveis; backup e restauração demonstrados; primeira execução real e repetição sem duplicação; campos manuais/fórmulas preservados; resultado observado no journal; timer validado na VPS e próximo disparo às 18h de Brasília. Enquanto essas evidências faltarem, código e arquivos de agenda prontos não representam aceite operacional.

Referências: [Google Sheets: quotas e retries](https://developers.google.com/workspace/sheets/api/limits), [Pluggy: rate limits](https://docs.pluggy.ai/en/reference/rate-limits), [systemd: calendário](https://www.freedesktop.org/software/systemd/man/latest/systemd.time.html), [systemd: timer](https://www.freedesktop.org/software/systemd/man/latest/systemd.timer.html).
