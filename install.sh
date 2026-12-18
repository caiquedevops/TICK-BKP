#!/bin/sh
# TICK-BKP - instalação no sistema (Debian/Ubuntu).
# Uso: extraia o pacote em qualquer pasta e execute: sudo sh tick-bkp/install.sh
#   Programa:    /opt/tick-bkp (só o root altera)
#   Comando:     /usr/local/bin/tick-bkp
#   Dados:       /var/lib/tick-bkp/ (tarefas, conexões, estado, logs, cofre em privado/; só o root acessa)
#   Agendador:   /etc/cron.d/tick-bkp (como root, a cada minuto)
#   Acesso:      root, quem usa "sudo tick-bkp" e quem está no grupo tick-bkp (criado aqui)
#                (/etc/sudoers.d/tick-bkp: o comando se eleva sozinho, sem senha, só para o TICK-BKP)
# Rodar de novo atualiza o programa sem apagar tarefas, conexões nem senhas.
# Atualizando da 0.8 ou anterior: as tarefas, conexões e senhas antigas de cada usuário são APAGADAS
# (decisão da 0.9; os backups já enviados aos destinos não são tocados).
#
# 0.11: cada etapa aparece no terminal com uma barra de progresso ("[3/8] ████░░░░ 37%  ... OK"), a tela final
# diz se foi INSTALADO, ATUALIZADO (versão antiga -> nova) ou REINSTALADO, e tudo vai para
# /var/lib/tick-bkp/logs/instalacao.log (data, versões, quem rodou, etapas e avisos).
set -u

SRC="$(cd "$(dirname "$(readlink -f "$0")")" && pwd)"
DEST=/opt/tick-bkp
DATA=/var/lib/tick-bkp
BIN=/usr/local/bin/tick-bkp
GROUP=tick-bkp
SUDOERS=/etc/sudoers.d/tick-bkp
LOG_FILE="$DATA/logs/instalacao.log"
TOTAL=8

# ---------------------------------------------------------------- visual (mesmas regras do menu, linux/ui.py)
TTY=0
[ -t 1 ] && TTY=1
COR=0
[ "$TTY" = 1 ] && [ -z "${NO_COLOR:-}" ] && [ "${TERM:-}" != "dumb" ] && COR=1
case "${LC_ALL:-${LC_CTYPE:-${LANG:-}}}" in
    *UTF-8*|*utf-8*|*UTF8*|*utf8*) CHEIO="█"; VAZIO="░"; LINHA="──────────────────────────────────────────────────────────────"; SETA="→" ;;
    *) CHEIO="#"; VAZIO="."; LINHA="--------------------------------------------------------------"; SETA="->" ;;
esac

cor() {  # cor <código> <texto>: só num terminal de verdade e sem NO_COLOR
    if [ "$COR" = 1 ]; then printf '\033[%sm%s\033[0m' "$1" "$2"; else printf '%s' "$2"; fi
}

versao_de() {  # versao_de <pasta do programa>: lê VERSION de core/version.py (vazio se não houver)
    [ -f "$1/core/version.py" ] || return 0
    sed -n 's/^VERSION = "\([0-9A-Za-z.+-]*\)"[[:space:]]*$/\1/p' "$1/core/version.py" | head -n 1
}

# Registro: guardado num arquivo temporário e gravado em $LOG_FILE no fim (a pasta só existe a partir da etapa 7).
# Sempre por mktemp (nome imprevisível, 600): sem ele, nada de nome fixo em /tmp, que outro usuário poderia
# trocar antes por um link e fazer o root gravar em qualquer arquivo.
REG="$(mktemp)" || { echo " Não foi possível criar um arquivo temporário (mktemp)."; exit 1; }
SAIDA="$(mktemp)" || { rm -f "$REG"; echo " Não foi possível criar um arquivo temporário (mktemp)."; exit 1; }
reg() { printf '%s\n' "$*" >> "$REG"; }

gravar_log() {  # junta o registro desta instalação ao log (só se a pasta central existir e não for link)
    if [ -d "$DATA" ] && [ ! -L "$DATA" ]; then
        if [ ! -d "$DATA/logs" ]; then mkdir -m 700 "$DATA/logs" 2>/dev/null || true; fi
        if [ -d "$DATA/logs" ] && [ ! -L "$DATA/logs" ] && [ ! -L "$LOG_FILE" ]; then
            { cat "$REG"; echo; } 2>/dev/null >> "$LOG_FILE" && chmod 600 "$LOG_FILE" 2>/dev/null
        fi
    fi
    rm -f "$REG" "$SAIDA"
}

PASSO=0
TITULO=""
AVISOS=""
barra() {  # barra <n>: "[n/8] ████░░░░  37%"
    cheios=$(( $1 * 20 / TOTAL )); b=""; i=0
    while [ "$i" -lt 20 ]; do
        if [ "$i" -lt "$cheios" ]; then b="$b$CHEIO"; else b="$b$VAZIO"; fi
        i=$((i + 1))
    done
    printf ' [%d/%d] %s %3d%%' "$1" "$TOTAL" "$(cor 36 "$b")" $(( $1 * 100 / TOTAL ))
}

etapa() {  # etapa "<título>": começa a etapa seguinte
    PASSO=$((PASSO + 1)); TITULO="$1"; AVISOS=""; : > "$SAIDA"
    reg "  [$PASSO/$TOTAL] $TITULO"
    if [ "$TTY" = 1 ]; then barra $((PASSO - 1)); printf '  %s ...' "$TITULO"; fi
}

info() {  # info "<texto>": detalhe ou aviso da etapa, mostrado embaixo dela
    AVISOS="$AVISOS        $1
"
    reg "        $1"
}

mostra_avisos() {  # detalhes da etapa embaixo dela; avisos em amarelo
    [ -n "$AVISOS" ] || return 0
    printf '%s' "$AVISOS" | while IFS= read -r l; do
        case "$l" in *Aviso*|*Atenção*) printf '%s\n' "$(cor 33 "$l")" ;; *) printf '%s\n' "$l" ;; esac
    done
}

ok() {  # fecha a etapa com OK e mostra os detalhes
    [ "$TTY" = 1 ] && printf '\r\033[K'
    barra "$PASSO"; printf '  %s ... %s\n' "$TITULO" "$(cor 32 OK)"
    mostra_avisos
    reg "        OK"
}

falhou() {  # falhou "<motivo>": fecha a etapa com FALHOU, mostra o motivo e encerra a instalação
    [ "$TTY" = 1 ] && printf '\r\033[K'
    barra "$PASSO"; printf '  %s ... %s\n' "$TITULO" "$(cor 31 FALHOU)"
    mostra_avisos
    printf '        %s\n' "$(cor 31 "$1")"
    reg "        FALHOU: $1"
    if [ -s "$SAIDA" ]; then
        echo "        Últimas linhas da saída:"
        tail -n 15 "$SAIDA" | sed 's/^/          /'
        reg "        Últimas linhas da saída:"
        tail -n 15 "$SAIDA" | sed 's/^/          /' >> "$REG"
    fi
    echo
    echo " $(cor 31 "INSTALAÇÃO INTERROMPIDA na etapa $PASSO de $TOTAL.") Corrija o problema acima e rode de novo."
    reg "  Resultado: INTERROMPIDA na etapa $PASSO de $TOTAL"
    if [ -d "$DATA" ] && [ "$(id -u)" -eq 0 ]; then echo " Registro: $LOG_FILE"; fi
    gravar_log
    exit 1
}

roda() {  # roda <comando...>: executa guardando a saída (mostrada só se der erro)
    "$@" >> "$SAIDA" 2>&1
}

SAIDA_PY=""
trap 'echo; echo " Instalação cancelada."; rm -f "$REG" "$SAIDA" ${SAIDA_PY:+"$SAIDA_PY"}; exit 130' HUP INT TERM

# ---------------------------------------------------------------- início
NOVA="$(versao_de "$SRC")"
[ -n "$NOVA" ] || NOVA="?"
ANTIGA="$(versao_de "$DEST")"
QUEM="${SUDO_USER:-$(id -un 2>/dev/null || echo root)}"

echo
echo " $(cor '1;36' "TICK-BKP v$NOVA · INSTALAÇÃO")"
echo " $LINHA"
if [ -z "$ANTIGA" ]; then
    MODO="instalação"; echo " Nenhuma instalação anterior em $DEST: o TICK-BKP $NOVA será INSTALADO."
elif [ "$ANTIGA" = "$NOVA" ]; then
    MODO="reinstalação"; echo " A versão $ANTIGA já está em $DEST: será REINSTALADA (tarefas, conexões e senhas mantidas)."
else
    MODO="atualização"; echo " Encontrada a versão $ANTIGA em $DEST: será ATUALIZADA para a $NOVA."
fi
echo
reg "==== $(date '+%d/%m/%Y %H:%M:%S') · TICK-BKP $NOVA · $MODO ===="
reg "  Quem rodou: $QUEM"
reg "  Versão anterior: ${ANTIGA:-nenhuma} · versão nova: $NOVA · pacote: $SRC"

# 1. Requisitos
etapa "Conferindo os requisitos (root e Python 3.9 ou superior)"
[ "$(id -u)" -eq 0 ] || falhou "A instalação é feita no sistema e precisa de root. Execute: sudo sh $0"
command -v python3 >/dev/null 2>&1 || falhou "Python 3 não encontrado. Instale com: sudo apt install python3 python3-venv"
python3 -c 'import sys; sys.exit(0 if sys.version_info >= (3, 9) else 1)' \
    || falhou "O TICK-BKP requer Python 3.9 ou superior (encontrado: $(python3 -V 2>&1))."
info "$(python3 -V 2>&1)"
if [ -L "$DATA" ]; then falhou "$DATA é um link simbólico: remova-o e rode a instalação de novo."; fi
ok

umask 022

# 2. Programa
etapa "Copiando o programa para $DEST"
roda mkdir -p "$DEST" || falhou "Não foi possível criar $DEST."
if [ "$SRC" != "$DEST" ]; then
    # Troca só o código; o ambiente virtual é refeito abaixo se precisar.
    roda rm -rf "$DEST/core" "$DEST/transport" "$DEST/linux" || falhou "Não foi possível remover o programa antigo."
    roda cp -R "$SRC/core" "$SRC/transport" "$SRC/linux" "$SRC/install.sh" "$SRC/requirements.txt" "$SRC/README.md" "$DEST/" \
        || falhou "Não foi possível copiar o programa."
else
    info "Rodando de dentro de $DEST: o programa não é copiado."
fi
roda find "$DEST" -name __pycache__ -type d -prune -exec rm -rf {} + || true
ok

# 3. Ambiente virtual
etapa "Preparando o ambiente virtual (.venv)"
if [ -x "$DEST/.venv/bin/python" ]; then
    info "Ambiente virtual já existe: reaproveitado."
else
    if ! roda python3 -m venv "$DEST/.venv"; then
        rm -rf "$DEST/.venv"
        falhou "Falta o pacote do ambiente virtual. Instale com: sudo apt install python3-venv"
    fi
    info "Ambiente virtual criado."
fi
ok

# 4. Dependências
etapa "Instalando as dependências (pip; pode levar alguns minutos)"
roda "$DEST/.venv/bin/python" -m pip install --quiet --disable-pip-version-check --upgrade pip \
    || falhou "Não foi possível atualizar o pip (confira a internet ou o proxy)."
roda "$DEST/.venv/bin/python" -m pip install --quiet --disable-pip-version-check -r "$DEST/requirements.txt" \
    || falhou "Não foi possível instalar as dependências de requirements.txt (confira a internet ou o proxy)."
ok

# 5. Compilação: gera os .pyc agora; depois os usuários comuns não conseguem (nem devem) gravar em /opt.
etapa "Compilando o programa"
roda "$DEST/.venv/bin/python" -m compileall -q "$DEST/core" "$DEST/transport" "$DEST/linux" \
    || falhou "Erro ao compilar o programa (pacote incompleto ou corrompido?)."
ok

# 6. Permissões e comando
etapa "Ajustando as permissões e o comando $BIN"
roda chown -R root:root "$DEST" || falhou "Não foi possível ajustar o dono de $DEST."
roda chmod -R u+rwX,go+rX,go-w "$DEST" || falhou "Não foi possível ajustar as permissões de $DEST."
roda chmod 755 "$DEST/linux/tick-bkp" || falhou "Não foi possível tornar o comando executável."
roda ln -sf "$DEST/linux/tick-bkp" "$BIN" || falhou "Não foi possível criar o comando $BIN."
ok

# 7. Pasta central (0.9): tudo do TICK-BKP fica aqui e só o root acessa. Um link no lugar dela é recusado.
#    Remove os dados da 0.3 a 0.8 (pastas de cada usuário, ~/.tick-bkp e a linha do crontab de cada um)
#    e grava o agendador em /etc/cron.d/tick-bkp.
etapa "Preparando a pasta de dados $DATA e o agendador (cron)"
[ -L "$DATA" ] && falhou "$DATA é um link simbólico: remova-o e rode a instalação de novo."
roda mkdir -p "$DATA" || falhou "Não foi possível criar $DATA."
roda chown root:root "$DATA" || falhou "Não foi possível ajustar o dono de $DATA."
roda chmod 700 "$DATA" || falhou "Não foi possível ajustar as permissões de $DATA."
SAIDA_PY="$(mktemp)" || falhou "Não foi possível criar um arquivo temporário (mktemp)."
if "$DEST/.venv/bin/python" -I "$DEST/linux/instalar.py" "$DATA" > "$SAIDA_PY" 2>&1; then RC_PY=0; else RC_PY=$?; fi
while IFS= read -r linha; do info "$linha"; done < "$SAIDA_PY"
cat "$SAIDA_PY" >> "$SAIDA"; rm -f "$SAIDA_PY"
# 1 = só o cron não foi gravado (o aviso já está acima); outro código = erro de verdade.
if [ "$RC_PY" -ne 0 ] && [ "$RC_PY" -ne 1 ]; then falhou "Erro ao preparar os dados (código $RC_PY)."; fi
[ "$RC_PY" -eq 0 ] && info "Agendador gravado em /etc/cron.d/tick-bkp."
ok

# 8. Acesso pelo grupo tick-bkp (criado se não existir; começa vazio): o comando tick-bkp chama o sudo sozinho,
#    sem senha, só para este programa (o caminho é fixo e só o root altera /opt/tick-bkp).
etapa "Configurando o grupo $GROUP e a regra do sudo"
if getent group "$GROUP" >/dev/null 2>&1; then
    info "Grupo $GROUP já existe."
else
    roda groupadd --system "$GROUP" || falhou "Não foi possível criar o grupo $GROUP."
    info "Grupo $GROUP criado."
fi
if [ -d /etc/sudoers.d ]; then
    TMP_SUDO="$(mktemp /etc/sudoers.d/.tick-bkp.XXXXXX)" || falhou "Não foi possível gravar em /etc/sudoers.d."
    printf '%s\n' "# TICK-BKP: quem está no grupo $GROUP usa a ferramenta sem senha (instalado pelo install.sh)" \
        "%$GROUP ALL=(root) NOPASSWD: $DEST/linux/tick-bkp" > "$TMP_SUDO"
    chmod 440 "$TMP_SUDO"
    if command -v visudo >/dev/null 2>&1 && ! visudo -cqf "$TMP_SUDO" >> "$SAIDA" 2>&1; then
        rm -f "$TMP_SUDO"
        info "Aviso: a regra do sudo não passou na conferência do visudo e não foi instalada."
    else
        mv -f "$TMP_SUDO" "$SUDOERS" || falhou "Não foi possível gravar $SUDOERS."
        info "Regra do sudo gravada em $SUDOERS."
    fi
else
    info "Aviso: /etc/sudoers.d não existe; o grupo $GROUP não se eleva sozinho (use sudo tick-bkp)."
fi
ok

# ---------------------------------------------------------------- resumo
FINAL="$(versao_de "$DEST")"
[ -n "$FINAL" ] || FINAL="$NOVA"
echo " $LINHA"
case "$MODO" in
    instalação)   RESULTADO="INSTALADO: TICK-BKP $FINAL em $DEST" ;;
    reinstalação) RESULTADO="REINSTALADO: TICK-BKP $FINAL (tarefas, conexões e senhas mantidas)" ;;
    *)            RESULTADO="ATUALIZADO: TICK-BKP $ANTIGA $SETA $FINAL (tarefas, conexões e senhas mantidas)" ;;
esac
echo " $(cor '1;32' "$RESULTADO")"
reg "  Resultado: $RESULTADO"
echo
echo " Quem pode usar: root, quem usa \"sudo tick-bkp\" e quem está no grupo $GROUP (só digita tick-bkp)."
echo " Incluir alguém no grupo: sudo usermod -aG $GROUP <usuário> (vale depois de sair e entrar de novo)."
MEMBROS="$(getent group "$GROUP" | cut -d: -f4)"
if [ -n "$MEMBROS" ]; then
    echo " $(cor 33 "Atenção: já estão no grupo $GROUP e passam a ter acesso total ao TICK-BKP: $MEMBROS")"
    reg "  Atenção: membros do grupo $GROUP com acesso total: $MEMBROS"
fi
if ! command -v sudo >/dev/null 2>&1; then
    echo " $(cor 33 "Aviso: o sudo não está instalado; só o root consegue usar a ferramenta. Instale com: apt install sudo")"
    reg "  Aviso: sudo não instalado"
fi
if ! command -v crontab >/dev/null 2>&1; then
    echo " $(cor 33 "Aviso: o cron não está instalado e os agendamentos não vão rodar. Instale com: sudo apt install cron")"
    reg "  Aviso: cron não instalado"
fi
echo " Registro da instalação: $LOG_FILE"
gravar_log
exit 0
