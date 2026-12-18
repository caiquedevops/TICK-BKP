"""Agendamentos das tarefas (lógica comum a todas as plataformas).

Cada tarefa pode ter vários agendamentos. Formatos (JSON):
  {"type": "once",     "at": "2026-12-20 22:00"}                       data específica
  {"type": "daily",    "time": "22:00"}                                todo dia nesse horário
  {"type": "interval", "minutes": 90, "start": "2026-12-14 10:00"}     a cada X minutos/horas
  {"type": "weekly",   "weeks": 2, "weekday": 4, "time": "23:00",
                       "start": "2026-12-14"}                          a cada X semanas (0=segunda)
  {"type": "monthly",  "months": 3, "day": 1, "time": "02:00",
                       "start": "2026-12"}                             a cada X meses (dia > fim do mês = último dia)

Quem dispara é a plataforma (no Linux, o cron chama `tick-bkp agendador` a cada minuto).
A regra de "está na hora" fica aqui:
  - last_occurrence(agendamento, agora): o último horário previsto até agora;
  - a tarefa roda se esse horário for posterior ao último já tratado (state/agendador.json).
    Se a máquina ficou desligada, roda uma vez ao voltar (sem repetir as perdidas).

Contrato: validate_schedule, last_occurrence, next_occurrence, describe_schedule. Erros: ScheduleError.
"""

from __future__ import annotations

import calendar
from datetime import date, datetime, timedelta
from typing import Any, Dict, List, Optional

WEEKDAYS = ["segunda", "terça", "quarta", "quinta", "sexta", "sábado", "domingo"]
TYPES = ("once", "daily", "interval", "weekly", "monthly")
DT_FMT = "%Y-%m-%d %H:%M"
# Anos aceitos nas datas: evita estouro do calendário (ex.: semanal a partir de 9999-12-31),
# que derrubaria o agendador de todas as tarefas a cada minuto.
MIN_YEAR, MAX_YEAR = 1970, 9000


class ScheduleError(Exception):
    pass


def _year_ok(year: int) -> None:
    if not (MIN_YEAR <= year <= MAX_YEAR):
        raise ScheduleError(f"ano fora do intervalo aceito ({MIN_YEAR} a {MAX_YEAR})")


def _time(value: str):
    try:
        t = datetime.strptime(value, "%H:%M")
    except (TypeError, ValueError):
        raise ScheduleError(f"horário inválido: {value!r} (use HH:MM)") from None
    return t.hour, t.minute


def _dt(value: str) -> datetime:
    try:
        return datetime.strptime(value, DT_FMT)
    except (TypeError, ValueError):
        raise ScheduleError(f"data e hora inválidas: {value!r} (use AAAA-MM-DD HH:MM)") from None


def _int(s: Dict[str, Any], key: str, low: int, high: int) -> int:
    v = s.get(key)
    if not isinstance(v, int) or isinstance(v, bool) or not (low <= v <= high):
        raise ScheduleError(f"{key} deve ser um número entre {low} e {high}")
    return v


def validate_schedule(s: Dict[str, Any]) -> None:
    if not isinstance(s, dict) or s.get("type") not in TYPES:
        raise ScheduleError("tipo de agendamento desconhecido")
    t = s["type"]
    if t == "once":
        _year_ok(_dt(s.get("at")).year)
    elif t == "daily":
        _time(s.get("time"))
    elif t == "interval":
        _int(s, "minutes", 1, 60 * 24 * 365)
        _year_ok(_dt(s.get("start")).year)
    elif t == "weekly":
        _int(s, "weeks", 1, 52)
        _int(s, "weekday", 0, 6)
        _time(s.get("time"))
        try:
            start = date.fromisoformat(s.get("start"))
        except (TypeError, ValueError):
            raise ScheduleError("data inicial inválida (use AAAA-MM-DD)") from None
        _year_ok(start.year)
    elif t == "monthly":
        _int(s, "months", 1, 120)
        _int(s, "day", 1, 31)
        _time(s.get("time"))
        try:
            start = datetime.strptime(s.get("start"), "%Y-%m")
        except (TypeError, ValueError):
            raise ScheduleError("mês inicial inválido (use AAAA-MM)") from None
        _year_ok(start.year)


# --------------------------------------------------------------------------- #
# Cálculo dos horários
# --------------------------------------------------------------------------- #

def _weekly_anchor(s) -> datetime:
    start = date.fromisoformat(s["start"])
    h, m = _time(s["time"])
    delta = (s["weekday"] - start.weekday()) % 7
    first = start + timedelta(days=delta)
    return datetime(first.year, first.month, first.day, h, m)


def _month_occurrence(s, k: int) -> datetime:
    start = datetime.strptime(s["start"], "%Y-%m")
    total = start.year * 12 + (start.month - 1) + k * s["months"]
    year, month = divmod(total, 12)
    month += 1
    day = min(s["day"], calendar.monthrange(year, month)[1])
    h, m = _time(s["time"])
    return datetime(year, month, day, h, m)


def last_occurrence(s: Dict[str, Any], now: datetime) -> Optional[datetime]:
    """Último horário previsto que seja <= now (None se ainda não houve nenhum)."""
    t = s["type"]
    if t == "once":
        at = _dt(s["at"])
        return at if at <= now else None
    if t == "daily":
        h, m = _time(s["time"])
        today = now.replace(hour=h, minute=m, second=0, microsecond=0)
        return today if today <= now else today - timedelta(days=1)
    if t == "interval":
        start = _dt(s["start"])
        if now < start:
            return None
        step = timedelta(minutes=s["minutes"])
        k = int((now - start) // step)
        return start + k * step
    if t == "weekly":
        anchor = _weekly_anchor(s)
        if now < anchor:
            return None
        step = timedelta(weeks=s["weeks"])
        k = int((now - anchor) // step)
        return anchor + k * step
    if t == "monthly":
        start = datetime.strptime(s["start"], "%Y-%m")
        k = max(0, ((now.year - start.year) * 12 + now.month - start.month) // s["months"] + 1)
        while k >= 0:
            occ = _month_occurrence(s, k)
            if occ <= now:
                return occ
            k -= 1
        return None
    raise ScheduleError("tipo de agendamento desconhecido")


def next_occurrence(s: Dict[str, Any], after: datetime) -> Optional[datetime]:
    """Próximo horário previsto depois de `after` (None se não houver mais)."""
    t = s["type"]
    after = after.replace(second=0, microsecond=0)
    if t == "once":
        at = _dt(s["at"])
        return at if at > after else None
    if t == "daily":
        h, m = _time(s["time"])
        today = after.replace(hour=h, minute=m)
        return today if today > after else today + timedelta(days=1)
    if t == "interval":
        start = _dt(s["start"])
        if after < start:
            return start
        return last_occurrence(s, after) + timedelta(minutes=s["minutes"])
    if t == "weekly":
        anchor = _weekly_anchor(s)
        if after < anchor:
            return anchor
        return last_occurrence(s, after) + timedelta(weeks=s["weeks"])
    if t == "monthly":
        k = 0
        last = last_occurrence(s, after)
        if last is not None:
            start = datetime.strptime(s["start"], "%Y-%m")
            k = ((last.year - start.year) * 12 + last.month - start.month) // s["months"] + 1
        return _month_occurrence(s, k)
    raise ScheduleError("tipo de agendamento desconhecido")


def next_run(schedules: List[Dict[str, Any]], after: datetime) -> Optional[datetime]:
    times = [n for n in (next_occurrence(s, after) for s in schedules) if n is not None]
    return min(times) if times else None


def describe_schedule(s: Dict[str, Any]) -> str:
    t = s.get("type")
    if t == "once":
        return f"uma vez em {_dt(s['at']):%d/%m/%Y às %H:%M}"
    if t == "daily":
        return f"todo dia às {s['time']}"
    if t == "interval":
        mins = s["minutes"]
        every = f"{mins // 60} hora(s)" if mins % 60 == 0 else f"{mins} minuto(s)"
        return f"a cada {every}, a partir de {_dt(s['start']):%d/%m/%Y %H:%M}"
    if t == "weekly":
        n = s["weeks"]
        every = "toda semana" if n == 1 else f"a cada {n} semanas"
        return f"{every}, {WEEKDAYS[s['weekday']]} às {s['time']} (a partir de {date.fromisoformat(s['start']):%d/%m/%Y})"
    if t == "monthly":
        n = s["months"]
        every = "todo mês" if n == 1 else f"a cada {n} meses"
        start = datetime.strptime(s["start"], "%Y-%m")
        return f"{every}, dia {s['day']} às {s['time']} (a partir de {start:%m/%Y})"
    return "agendamento desconhecido"


def due_tasks(tasks, state: Dict[str, str], now: datetime):
    """Devolve [(tarefa, horário_previsto)] das tarefas que devem rodar agora.

    `state` guarda, por tarefa, o último horário previsto já tratado ("AAAA-MM-DD HH:MM").
    """
    due = []
    for task in tasks:
        if not task.schedules or getattr(task, "schedule_enabled", True) is not True:
            continue
        occs = [o for o in (last_occurrence(s, now) for s in task.schedules) if o is not None]
        if not occs:
            continue
        latest = max(occs)
        done = state.get(task.id)
        if done is None:
            continue  # sem marco inicial: o agendador grava "agora" e não roda horários passados
        if latest > datetime.strptime(done, DT_FMT):
            due.append((task, latest))
    return due


# --------------------------------------------------------------------------- #
# Execução das tarefas agendadas (chamada pelo agendador da plataforma)
# --------------------------------------------------------------------------- #

def _valid_mark(value: Any) -> bool:
    try:
        datetime.strptime(value, DT_FMT)
    except (TypeError, ValueError):
        return False
    return True


def load_state(paths) -> Dict[str, str]:
    """Lê o estado do agendador. Valores ilegíveis são descartados (a tarefa ganha um marco novo),
    para que um arquivo corrompido não derrube o agendador a cada minuto."""
    from .config import ConfigError, read_json
    if not paths.schedule_state.exists():
        return {}
    try:
        data = read_json(paths.schedule_state)
        return {k: v for k, v in data.get("tasks", {}).items() if isinstance(k, str) and _valid_mark(v)}
    except (ConfigError, AttributeError, OSError):
        return {}


def save_state(paths, state: Dict[str, str]) -> None:
    from .config import write_json_atomic
    write_json_atomic(paths.schedule_state, {"format": 1, "tasks": state})


def mark_baseline(paths, task_id: str, now: Optional[datetime] = None) -> None:
    """Marca 'agora' como ponto de partida: horários já passados não são executados."""
    state = load_state(paths)
    state[task_id] = (now or datetime.now()).strftime(DT_FMT)
    save_state(paths, state)


def run_scheduled(paths, now: Optional[datetime] = None, transport_factory=None) -> List[str]:
    """Executa as tarefas cujo horário chegou. Devolve as mensagens do que foi feito.

    Usa uma trava própria: se o agendador anterior ainda estiver rodando (backup longo),
    esta chamada não faz nada.
    """
    from .backup import BackupError, TaskLock, run_task
    from .config import ConfigError, ConnectionStore, TaskStore
    from .logger import Logger
    from .secrets import Vault, VaultError

    now = (now or datetime.now()).replace(second=0, microsecond=0)
    paths.ensure()
    lock = TaskLock(paths.state_dir / "agendador.lock")
    try:
        lock.acquire()
    except BackupError:
        return ["agendador anterior ainda em execução"]
    messages: List[str] = []
    logger = Logger(paths.logs_dir)
    try:
        tasks = TaskStore(paths).load()
        state = load_state(paths)
        changed = False
        for t in tasks:
            if t.schedules and t.id not in state:
                state[t.id] = now.strftime(DT_FMT)
                changed = True
        if changed:
            save_state(paths, state)
        due = due_tasks(tasks, state, now)
        if not due:
            return messages
        conns = {c.id: c for c in ConnectionStore(paths).load()}
        vault = None
        for task, occurrence in due:
            # Marca antes de rodar: se der erro, não fica repetindo a cada minuto.
            state[task.id] = occurrence.strftime(DT_FMT)
            save_state(paths, state)
            logger.info(f'Agendador: iniciando a tarefa "{task.name}" (horário previsto {occurrence:%d/%m/%Y %H:%M})')
            conn = conns.get(task.connection_id)
            if conn is None:
                logger.error(f'Agendador: a tarefa "{task.name}" usa uma conexão que não existe mais')
                messages.append(f"{task.id}: conexão inexistente")
                continue
            password = None
            if conn.needs_secret():
                try:
                    vault = vault or Vault.load(paths)
                    password = vault.get(conn.secret_ref)
                except VaultError as exc:
                    logger.error(f'Agendador: tarefa "{task.name}" não executada: {exc}')
                    messages.append(f"{task.id}: {exc}")
                    continue
            db_password = None
            if task.is_database:
                try:
                    vault = vault or Vault.load(paths)
                    db_password = vault.get(task.db_secret_ref)
                except VaultError as exc:
                    logger.error(f'Agendador: tarefa "{task.name}" não executada: senha do banco: {exc}')
                    messages.append(f"{task.id}: {exc}")
                    continue
            try:
                result = run_task(task, conn, paths, password, Logger(paths.logs_dir), transport_factory,
                                  db_password=db_password, started_by="agendador")
                messages.append(f"{task.id}: {result.label}")
            except BackupError as exc:
                logger.warn(f'Agendador: tarefa "{task.name}" não executada: {exc}')
                messages.append(f"{task.id}: {exc}")
    except ConfigError as exc:
        logger.error(f"Agendador: configuração inválida: {exc}")
        messages.append(str(exc))
    finally:
        lock.release()
    return messages
