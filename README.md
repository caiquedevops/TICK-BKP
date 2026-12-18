# TICK-BKP

Versão **0.14**

Ferramenta de backup de arquivos, pastas e bancos de dados (MySQL/MariaDB e PostgreSQL) para Linux
(Debian/Ubuntu), usada pelo terminal por um menu numerado. Funciona em qualquer terminal e via SSH. É instalada no sistema e
usada pelo comando `tick-bkp` por quem administra o servidor: o root, quem usa `sudo` e quem está no grupo
`tick-bkp` (criado pelo instalador). Todos eles veem, editam, executam e excluem todas as tarefas e conexões. Versões para Windows e Android virão depois, reaproveitando
a mesma estrutura.

## O que faz

- Copia arquivos e pastas para: **pasta local/montada**, **SFTP**, **Samba (SMB)**, **FTP** e **FTPS**.
- Copia **bancos de dados** MySQL/MariaDB e PostgreSQL da própria máquina: um `.sql.zip` por banco a
  cada execução, conferido antes e depois do envio (veja "Backup de banco de dados").
- Dois tipos de backup, escolhidos por tarefa:
  - **Compactado:** cada execução gera um `.zip` ou `.tar.gz` novo.
  - **Espelhado:** arquivos copiados como estão, em um de três modos:
    - **A)** pasta nova por execução (`18-12-2026_11h19m/`);
    - **B)** espelho único direto no destino, sobrescrevendo (a versão anterior se perde);
    - **C)** espelho único em `Origem/` + histórico (a versão anterior vai para `_versoes/<data>/`).
- Pastas vazias também são copiadas.
- Ao digitar a origem, **Tab completa o caminho** (ex.: `/ho` + Tab = `/home/`; Tab duas vezes lista as opções).
- **Incremental** (recomendado: só o que mudou desde a última execução) ou **completo** (envia tudo).
- Lista de arquivos/pastas a ignorar em cada tarefa (ex.: `*.tmp`, `cache/`).
- Verifica cada arquivo enviado (tamanho e data). Nada é dado como concluído sem verificação.
- **Conexões salvas:** o destino (servidor, porta, usuário, senha e pasta) é cadastrado uma vez e
  reaproveitado por várias tarefas. Por padrão a tarefa grava direto na pasta da conexão; ao criar
  a tarefa dá para pedir uma pasta com o nome dela (`<pasta da conexão>/<nome da tarefa>/`).
- **Agendamento** por tarefa, ligado ou desligado: data específica, todo dia num horário,
  a cada X minutos/horas, a cada X semanas ou a cada X meses (pode ter vários por tarefa).
- Antes de enviar (espelhado B e C), confere se algum arquivo sumiu do destino e o envia de novo,
  com aviso no log.
- Toda conexão é testada ao ser cadastrada ou editada; se o teste falhar, dá para corrigir,
  cancelar ou salvar marcada com falha (nenhuma tarefa pode usá-la até passar num teste).
- A conexão também é testada sempre que é escolhida numa tarefa (mesmo já salva).
- Telas com cabeçalhos em maiúsculas, listas em cartões e cores (desligue com `NO_COLOR=1`).
- A tela inicial mostra as 3 últimas tarefas executadas e a situação de cada uma
  (Concluída, Em andamento ou Erro).
- Senhas dos servidores e dos bancos criptografadas (AES-256-GCM) num cofre central que só o root lê.
- Logs legíveis, sem senhas, com o nome de quem fez cada ação (ex.: "Tarefa "Docs" alterada por joao").
- Nada é apagado no destino, a não ser que a tarefa tenha a opção ativada (vem desligada).

## Instalação (com sudo)

Requer Python 3.9 ou superior, o pacote do ambiente virtual, o cron (para os agendamentos) e o sudo
(para quem não é root):

```
sudo apt install python3 python3-venv cron sudo
```

Extraia o pacote em qualquer pasta e rode o instalador como root:

```
tar -xzf tick-bkp-0.14.tar.gz && sudo sh tick-bkp/install.sh
```

Para o backup de banco, a máquina precisa dos programas do banco (normalmente já vêm com o servidor):
`sudo apt install mariadb-client` (MySQL/MariaDB) ou `sudo apt install postgresql-client` (PostgreSQL).

O programa vai para `/opt/tick-bkp`, o comando `tick-bkp` fica em `/usr/local/bin` e o agendador em
`/etc/cron.d/tick-bkp`. Rodar o instalador de novo atualiza o programa sem apagar tarefas, conexões nem
senhas (veja "Atualizando" para quem vem da 0.8 ou anterior).

O instalador mostra cada etapa com uma barra de progresso e termina dizendo se o TICK-BKP foi **INSTALADO**,
**ATUALIZADO** (ex.: `ATUALIZADO: TICK-BKP 0.13 → 0.14`) ou **REINSTALADO**. Se uma etapa falhar, ela aparece
como FALHOU com o motivo e a instalação para. Tudo fica registrado em `/var/lib/tick-bkp/logs/instalacao.log`.

## Quem pode usar

A ferramenta roda sempre como root, para ler qualquer origem e usar um cofre só. Podem usá-la:

- o **root**;
- quem usa **`sudo tick-bkp`**;
- quem está no grupo **`tick-bkp`**, criado pelo instalador (começa vazio): basta digitar `tick-bkp`, e o comando se eleva sozinho, sem
  pedir senha, só para o TICK-BKP (regra em `/etc/sudoers.d/tick-bkp`, instalada pelo instalador).

Para dar acesso a alguém: `sudo usermod -aG tick-bkp <usuário>` (vale depois de sair e entrar de novo).
Para tirar: `sudo gpasswd -d <usuário> tick-bkp`. Os demais recebem "Sem permissão" ao abrir a ferramenta.

**Atenção:** quem está no grupo `tick-bkp` consegue fazer backup de qualquer arquivo do servidor (por exemplo,
`/etc/shadow`) para um destino dele. Coloque no grupo só quem já administra o servidor. Se o grupo já
existir, o instalador mostra quem está nele.

Todos veem, editam, executam e excluem todas as tarefas e conexões. Cada ação fica no log com o nome de quem
a fez, e cada execução manual registra "Executada por: <usuário>" (as do cron, "agendador").

## Uso

```
tick-bkp                   # abre o menu
tick-bkp executar docs     # executa a tarefa "docs" direto
tick-bkp agendador         # roda as tarefas agendadas que estão na hora (usado pelo cron do sistema)
tick-bkp --versao
```

Menu:

```
 1. Tarefas    (Criar, Editar, Executar, Excluir, Detalhar, Logs)
 2. Conexões   (Cadastrar, Editar, Testar, Excluir, Detalhar)
 3. Ver logs
 4. Help       (este guia)
 0. Sair
```

Toda escolha tem a opção **0. Voltar**. Nas perguntas `[S/N]`, Enter escolhe a opção mais segura.
Ao entrar em Tarefas ou em Conexões, um resumo de todas aparece no topo (situação, última execução e agendamento das
tarefas; protocolo, servidor, teste e quantas tarefas usam cada conexão).

Os logs (Ver logs e Tarefas > Logs) e o Help abrem como no `less`: as setas e PgUp/PgDn sobem e descem, `/` busca
e `q` volta ao menu. Os logs abrem no fim, com o mais novo embaixo. Sem o `less` instalado, o texto aparece página por
página. **Tarefas > Logs** mostra as últimas execuções da tarefa escolhida.

- **Criar tarefa:** escolha o que copiar (**Arquivos e pastas** ou **Banco de dados**) e uma conexão,
  ou cadastre uma nova. O resumo final permite **Salvar**, **Editar** ou **Cancelar**. Em qualquer escolha,
  **0 Voltar** volta para a pergunta anterior (na primeira, sai sem criar); Ctrl+C cancela tudo.
- **Executar:** a tarefa roda em segundo plano e a tela acompanha o log e a porcentagem. **Enter** volta ao menu e a
  tarefa continua (mesmo saindo do TICK-BKP); **Ctrl+C** pergunta se quer parar a tarefa (fica registrada como Erro).
  Enquanto roda, manual ou agendada, a situação aparece como **Em andamento - 42%** na tela inicial e em Tarefas, e
  o Detalhar mostra a etapa e a previsão de término (ex.: "termina em ~12 min (às 15:20)"). No compactado, a
  porcentagem vai até 50% na compactação e até 100% no envio; no banco, avança por banco copiado.
- **Origens:** `/srv/docs` copia a pasta inteira (no destino e no zip: `docs/...`); `/srv/docs/*` copia só o que
  está dentro dela (no destino e no zip, os arquivos ficam direto na raiz). Tab completa o caminho. Duas origens
  `/*` com arquivos de mesmo nome não são aceitas (cairiam no mesmo lugar). No espelhado B sem pasta da tarefa, um item de
  `/*` com o nome de algo de outra tarefa no mesmo destino (ex.: `Origem/`, `_versoes/`, a pasta ou o backup dela) não
  é copiado e a execução fica com falhas: renomeie o item ou ligue a pasta da tarefa.
- **Editar tarefa:** mostra os detalhes e pergunta o que mudar (nome, origens, itens ignorados,
  conexão, tipo, modo ou agendamento; numa tarefa de banco: dados do banco, bancos copiados, conexão,
  pasta da tarefa ou agendamento). Ao trocar a conexão, a ferramenta confere se o novo destino
  já tem os arquivos e, se faltar algo, pergunta se quer executar o backup na hora. A primeira
  execução num destino novo sempre envia tudo.
- **Excluir tarefa:** mostra os detalhes, pede confirmação e o nome da tarefa digitado exatamente.
- **Agendamento:** em Editar > Agendamento você adiciona, remove, liga ou desliga. O início é
  **AGORA** por padrão; para outro momento, informe a data e depois a hora. O agendador do cron do
  sistema confere as tarefas a cada minuto. Horários que passaram com o computador desligado não
  são executados depois.
- No Samba, informe só a **Pasta de Destino (SMB)**: o primeiro nome é o compartilhamento
  (ex.: `/backups/servidores` grava no compartilhamento `backups`, pasta `servidores`; num compartilhamento
  `arquivos` com a pasta `TECNOLOGIA\Backups`, informe `arquivos/TECNOLOGIA/Backups`).
- Não é possível cadastrar duas conexões com o mesmo protocolo, servidor, porta e pasta (FTP e FTPS contam como
  iguais). O mesmo servidor e pasta com outro protocolo (ex.: SMB e FTP) é permitido.
- O teste da conexão confere também se o destino deixa **mover e excluir**. Sem essa permissão a conexão
  serve, mas não para tarefas com "Apagar no destino o que for apagado na origem".

Na primeira conexão SFTP, a ferramenta mostra a impressão digital da chave do servidor e pede
confirmação. Se a chave mudar depois, a conexão é recusada (pode ser um ataque).

## Backup de banco de dados

Ao criar a tarefa, escolha **Banco de dados** e informe:

- o tipo: **MySQL/MariaDB** ou **PostgreSQL** (sempre na própria máquina, `127.0.0.1`);
- a porta (Enter usa a padrão: 3306 ou 5432), o usuário e a senha do banco (a senha vai para o cofre);
- quais bancos copiar: **todos** (os criados depois também entram), **só alguns** ou **todos, menos alguns**.

O login é testado na hora e o resultado aparece na tela (programas, login e bancos encontrados). Depois,
a estrutura de cada banco escolhido é lida para conferir as permissões. Se algo falhar, dá para corrigir
os dados ou cancelar.

Cada execução gera um arquivo por banco, enviado pela conexão da tarefa:
`<id da tarefa>_DD-MM-AAAA_HHhMMm_<banco>.sql.zip` (ou `DD-MM-AAAA_HHhMMm_<banco>.sql.zip` dentro da
pasta da tarefa). A cópia só vale se o programa do banco terminar sem erro, a linha de conclusão aparecer
no fim do SQL e o zip passar na conferência; depois, o arquivo enviado é verificado no destino.
A ferramenta mantém uma folga de espaço livre no disco (o banco costuma estar no mesmo disco).

### Usuário de backup (recomendado)

Crie um usuário só para o backup, com permissão de leitura. MySQL/MariaDB (como administrador,
`sudo mariadb`):

```
CREATE USER 'backup'@'localhost' IDENTIFIED BY 'troque-esta-senha';
GRANT SELECT, SHOW VIEW, TRIGGER, EVENT, LOCK TABLES, SHOW DATABASES ON *.* TO 'backup'@'localhost';
```

Se o servidor usar `skip-name-resolve`, crie o usuário como `'backup'@'127.0.0.1'`.

PostgreSQL 14 ou mais novo (como administrador, `sudo -u postgres psql`):

```
CREATE ROLE backup LOGIN PASSWORD 'troque-esta-senha';
GRANT pg_read_all_data TO backup;
```

### Restaurar

O arquivo recria o banco com o mesmo nome. Se o banco ainda existir, renomeie ou apague antes.

```
unzip -p arquivo.sql.zip | sudo mariadb                    # MySQL/MariaDB
unzip -p arquivo.sql.zip | sudo -u postgres psql -d postgres   # PostgreSQL
```

Sem o `unzip`: `python3 -m zipfile -e arquivo.sql.zip .` extrai o `.sql`.

### Limites

- Usuários, papéis e permissões do servidor não entram na cópia, só os bancos.
- MySQL/MariaDB: a cópia é consistente para tabelas InnoDB; tabelas de outro tipo (ex.: MyISAM) geram
  aviso no log.
- PostgreSQL: o `pg_dump` da máquina precisa ser da versão do servidor ou mais novo (a ferramenta avisa).

## Onde ficam os dados

| Pasta/arquivo | Conteúdo | Quem acessa |
|---|---|---|
| `/opt/tick-bkp/` | programa | todos leem; só o root altera |
| `/var/lib/tick-bkp/` | `tarefas.json` e `conexoes.json` (sem senhas) | só o root |
| `/var/lib/tick-bkp/estado/` | registro da última execução (incremental) e do agendador | só o root |
| `/var/lib/tick-bkp/logs/` | um log por dia | só o root |
| `/var/lib/tick-bkp/privado/` | `secrets.vault` e `secrets.key` (senhas criptografadas e a chave), `known_hosts` | só o root |
| `/var/lib/tick-bkp/tmp/` | cópia do banco até o envio | só o root |
| `/etc/cron.d/tick-bkp` | agendador (a cada minuto, como root) | só o root altera |
| `/etc/sudoers.d/tick-bkp` | acesso do grupo `tick-bkp` sem senha, só para o TICK-BKP | só o root altera |

## Atualizando

Basta rodar o instalador novo (`sudo sh tick-bkp/install.sh`).

**Da 0.8 ou anterior para a 0.9:** as tarefas, conexões e senhas antigas são **apagadas** (a pasta
`/var/lib/tick-bkp/usuarios/`, a pasta `~/.tick-bkp` de cada usuário que usava a ferramenta e a linha do
TICK-BKP no crontab de cada um). Cadastre as conexões e as tarefas de novo. Os backups já enviados aos
destinos não são tocados.

**Da 0.13 para a 0.14:** nada muda nas tarefas, conexões e senhas.

**Da 0.12 para a 0.13:** as execuções novas usam `18-12-2026_11h19m` (com "m" depois dos minutos); as da 0.12
(`18-12-2026_11h19`) ficam no destino com o nome que tinham.

**Da 0.11 para a 0.12:** as tarefas continuam como estão (pasta completa). As execuções novas usam o nome
`18-12-2026_10h16` (dia-mês-ano e hora); as antigas (`2026-12-17_101500`) ficam no destino com o nome antigo.

**Da 0.10 para a 0.11:** nada muda nas tarefas, conexões e senhas.

**Da 0.9 para a 0.10:** as tarefas e conexões continuam. As tarefas espelhadas no modo B passam a gravar
direto no destino (sem `Origem/`): a primeira execução envia tudo de novo e a pasta `Origem/` antiga fica no
destino até você apagá-la. Teste de novo as conexões (Conexões > Testar) para conferir a permissão de excluir.

Na 0.5 as tarefas passaram a gravar direto na pasta da conexão e o espelho passou a se chamar `Origem/`:
quem vem da 0.3 ou 0.4 tem tudo enviado de novo na primeira execução, e as pastas antigas
(`<id>/espelho/`) continuam no destino até você apagá-las.

As versões 0.1 e 0.2 ficavam em `~/tick-bkp` e não são convertidas: instale com o instalador,
cadastre de novo as conexões e as tarefas e, depois, apague `~/tick-bkp` e a linha antiga
do TICK-BKP no seu crontab (`crontab -e`).

## Licença

TICK-BKP é software livre, distribuído sob a licença GNU GPL versão 3 (GPL-3.0). O texto completo está no
arquivo `LICENSE`.
