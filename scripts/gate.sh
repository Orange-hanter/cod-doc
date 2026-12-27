#!/usr/bin/env bash
# Полный CI-гейт одной командой — тихий на зелёном, подробный на красном.
#
# Зачем не четыре вызова подряд: успешный прогон печатает ~2400 точек pytest,
# сводку warnings и четыре «всё ок». Эта информация имеет нулевую энтропию —
# она ничего не сообщает, но занимает место и в терминале, и в контексте
# агента. Здесь вывод шагов уходит в лог-файл, на stdout попадает строка
# «→ шаг…» на каждый старт и одна итоговая; при падении печатается выжимка
# по каждому упавшему шагу и путь к логу.
#
# Шаги и их порядок повторяют .github/workflows/ci.yml — быстрые впереди.
# Гоняются ВСЕ четыре, даже если ранний упал: один прогон должен давать полную
# картину, иначе «починил ruff → узнал про mypy → починил → узнал про pytest»
# растягивается на три прогона.
#
# Сколько идёт: почти всё время — pytest, ~5 минут на репо текущего размера
# (ruff/format — секунды, mypy с тёплым кэшем — секунды, холодный — до минуты).
# Отсюда правило для зовущих скриптом/агентом: запускать в фоне или с таймаутом
# от 10 минут. Молчание в пайпе — норма, а не зависание: `gate.sh | tail` и
# `git push` (вывод хука) показывают текст только по завершении; в фоновом
# же логе строки «→ шаг…» появляются по мере продвижения.
#
# Где идёт pytest. На машине владельца (Mac, 8 ГБ) полный прогон с `-n auto`
# троттлит систему: тот же гейт шёл 28 минут вместо 5 и падал таймаутами в
# несвязанных тестах. Поэтому, если в PATH есть `test-remote`, шаг pytest
# уезжает на arch: дерево синкается туда, окружение ставится из `uv.lock`
# (`uv run --frozen --extra dev`, как `uv sync --frozen` в CI), код возврата
# возвращается обратно. ruff/format/mypy остаются локальными — секунды.
# Локально pytest идёт, если:
#   - задан `CI` (GitHub Actions, там нет ни arch, ни test-remote);
#   - задан `GATE_LOCAL=1` или `TEST_LOCAL=1` (тест требует самого macOS);
#   - `test-remote` нет в PATH (чужая машина);
#   - arch недоступен: `test-remote` вернул 255 — тогда прогон повторяется
#     локально, а в итоговой строке остаётся примечание.
#
# Использование:
#   scripts/gate.sh             # весь гейт
#   scripts/gate.sh --affected  # pytest только по затронутым тестам ветки
#   scripts/gate.sh --log       # плюс путь к логу даже на зелёном
#
# `--affected` берёт список у scripts/affected_tests.py (граф импортов от
# origin/main). Полный набор остаётся за CI: он идёт на каждый PR и на main.
# Если список построить не удалось, гоняется полный набор.
#
# Код возврата: 0 — все шаги зелёные, иначе число упавших шагов.

set -uo pipefail

REPO_ROOT="$(git rev-parse --show-toplevel)"
cd "$REPO_ROOT" || exit 1
# Корень основного чекаута: у linked worktree своего .venv обычно нет, а
# `uv sync` на каждый worktree — сотни мегабайт. Считаем до сброса GIT_DIR
# ниже: из хука worktree git-common-dir находится только через него.
MAIN_ROOT="$(dirname "$(git rev-parse --path-format=absolute --git-common-dir)")"

# rich красит вывод CLI внутри CliRunner, и строковые ассерты падают на
# ANSI-кодах — см. CLAUDE.md §«Конвенции».
unset FORCE_COLOR

# ADO-212: при push из worktree git отдаёт хуку GIT_DIR=<repo>/.git/worktrees/<имя>.
# Унаследовав его, git-фикстуры тестов (`git -C <tmp_path> init/add/commit`)
# работают не со своим временным каталогом, а с этим репозиторием: `init` пишет
# core.bare=true в общий конфиг, `commit` кладёт на ветку дерево из одних
# файлов фикстуры. Сбрасываем после `git rev-parse` выше — ему GIT_DIR как раз
# нужен, чтобы найти корень worktree. Тот же сброс стоит в tests/conftest.py:
# раннер — не единственный способ запустить pytest из хука.
unset GIT_DIR GIT_WORK_TREE GIT_INDEX_FILE GIT_COMMON_DIR GIT_OBJECT_DIRECTORY \
  GIT_ALTERNATE_OBJECT_DIRECTORIES GIT_PREFIX GIT_NAMESPACE

LOG_DIR="${TMPDIR:-/tmp}"
# X-ы обязаны быть в КОНЦЕ шаблона: BSD-mktemp (macOS) не умеет суффикс после
# них и падает с обманчивым «File exists». Без проверки дальше весь прогон
# пишется в пустое имя, и красный гейт печатает четыре пустых раздела.
LOG="$(mktemp "${LOG_DIR%/}/cod-doc-gate.XXXXXX")" || {
  echo "GATE НЕ ЗАПУЩЕН: не удалось создать лог в ${LOG_DIR}" >&2
  exit 127
}
SHOW_LOG_ON_GREEN=0
AFFECTED=0
for arg in "$@"; do
  case "$arg" in
    --log) SHOW_LOG_ON_GREEN=1 ;;
    --affected) AFFECTED=1 ;;
    *) echo "gate.sh: неизвестный аргумент $arg" >&2; exit 127 ;;
  esac
done

# Выжимка из лога упавшего шага: сколько строк печатать на stdout.
EXCERPT_LINES=60

FAILED=()
NOTES=()

# Бинарь из .venv worktree, затем из .venv основного чекаута, иначе из PATH:
# на CI никакого .venv нет.
bin() {
  local name="$1"
  if [[ -x "$REPO_ROOT/.venv/bin/$name" ]]; then
    echo "$REPO_ROOT/.venv/bin/$name"
  elif [[ -x "$MAIN_ROOT/.venv/bin/$name" ]]; then
    echo "$MAIN_ROOT/.venv/bin/$name"
  elif command -v "$name" >/dev/null 2>&1; then
    command -v "$name"
  else
    echo ""
  fi
}

run_step() {
  local label="$1"; shift
  local start elapsed status
  start=$SECONDS

  {
    echo "===== $label"
    echo "\$ $*"
  } >>"$LOG"

  # Живость: шаги пишут только в лог, из-за чего долгий pytest неотличим от
  # зависания. Строка на старт — минимальный сигнал: в фоновом логе видно
  # продвижение с первой секунды. pytest помечен как долгий шаг.
  if [[ "$label" == "pytest" ]]; then
    echo "→ pytest${PYTEST_WHERE}… (${PYTEST_SCOPE})"
  else
    echo "→ ${label}…"
  fi

  "$@" >>"$LOG" 2>&1
  status=$?
  elapsed=$((SECONDS - start))

  echo "===== $label → exit $status (${elapsed}s)" >>"$LOG"
  [[ $status -ne 0 ]] && FAILED+=("$label")
  return $status
}

# --- шаг 4: где и с какими флагами гонять pytest ---
pytest_targets=(tests/)
PYTEST_SCOPE="весь набор, самый долгий шаг, ~5 минут"
if [[ $AFFECTED -eq 1 ]]; then
  py="$(bin python)"
  if picked="$("${py:-python3}" "$REPO_ROOT/scripts/affected_tests.py")"; then
    if [[ -z "$picked" ]]; then
      pytest_targets=()
      NOTES+=("код и тесты не менялись — pytest пропущен")
    elif [[ "$picked" != "tests/" ]]; then
      pytest_targets=()
      while IFS= read -r file; do pytest_targets+=("$file"); done <<<"$picked"
      PYTEST_SCOPE="затронутые файлы: ${#pytest_targets[@]}"
      NOTES+=("${PYTEST_SCOPE}, полный набор — в CI")
    fi
  else
    NOTES+=("затронутые тесты не определены — шёл полный набор")
  fi
fi
pytest_args=(${pytest_targets[@]+"${pytest_targets[@]}"} -q --tb=short --timeout=120)
# `loadfile`, а не дефолтный `load`: тесты делят внутрипроцессные глобалы,
# и файл целиком на одном воркере сохраняет порядок обычного прогона.
XDIST_ARGS=(-n auto --dist loadfile)

REMOTE=0
if [[ -z "${CI:-}" && "${GATE_LOCAL:-}" != "1" && "${TEST_LOCAL:-}" != "1" ]] \
  && command -v test-remote >/dev/null 2>&1; then
  REMOTE=1
fi
PYTEST_WHERE=""
[[ $REMOTE -eq 1 ]] && PYTEST_WHERE=" на arch"

# Локальная команда pytest: собирается и для запасного пути, когда arch недоступен.
local_pytest_cmd() {
  local py pytest
  pytest="$(bin pytest)"
  [[ -z "$pytest" ]] && return 1
  LOCAL_PYTEST=("$pytest" "${pytest_args[@]}")
  py="$(bin python)"
  if [[ -n "$py" ]] && "$py" -c "import xdist" >/dev/null 2>&1; then
    LOCAL_PYTEST+=("${XDIST_ARGS[@]}")
  else
    NOTES+=("без xdist — venv отстал от pyproject, почини: uv sync --extra dev")
  fi
}

# Удалённый pytest: окружение на arch ставится из uv.lock, xdist в нём есть всегда.
# 255 — код test-remote «arch недоступен» (pytest таких кодов не возвращает):
# тогда тот же шаг повторяется локально, лог сохраняет обе попытки.
remote_pytest() {
  test-remote uv run --frozen --extra dev pytest "${pytest_args[@]}" "${XDIST_ARGS[@]}"
  local rc=$?
  if [[ $rc -eq 255 ]]; then
    echo "test-remote: arch недоступен (255) — pytest локально"
    NOTES+=("arch недоступен — pytest шёл локально")
    if ! local_pytest_cmd; then
      echo "нет pytest ни в .venv, ни в PATH"
      return 127
    fi
    "${LOCAL_PYTEST[@]}"
    return $?
  fi
  return $rc
}

RUFF="$(bin ruff)"
MYPY="$(bin mypy)"
missing=""
[[ -z "$RUFF" ]] && missing+=" ruff"
[[ -z "$MYPY" ]] && missing+=" mypy"
if [[ $REMOTE -eq 0 ]] && ! local_pytest_cmd; then
  missing+=" pytest"
fi
if [[ -n "$missing" ]]; then
  echo "GATE НЕ ЗАПУЩЕН: нет${missing} ни в .venv (worktree и основного чекаута), ни в PATH." >&2
  echo "Поставь окружение: uv sync --extra dev" >&2
  exit 127
fi

TOTAL_START=$SECONDS
run_step "ruff"   "$RUFF" check cod_doc/ tests/
run_step "format" "$RUFF" format --check cod_doc/ tests/
run_step "mypy"   "$MYPY" cod_doc/ tests/
if [[ ${#pytest_targets[@]} -eq 0 ]]; then
  :
elif [[ $REMOTE -eq 1 ]]; then
  run_step "pytest" remote_pytest
else
  run_step "pytest" "${LOCAL_PYTEST[@]}"
fi
TOTAL=$((SECONDS - TOTAL_START))

# Из хвоста pytest — только счётчики: «2419 passed, 1 skipped». Время шага
# уже есть в общей длительности, warnings в одну строку не нужны.
tally="$(grep -oE '[0-9]+ (passed|failed|error)[^)]*' "$LOG" | tail -1 \
  | sed -E 's/,? *[0-9]+ warnings?//; s/ +in +[0-9].*$//; s/ *$//')"
[[ -z "$tally" && ${#pytest_targets[@]} -gt 0 ]] && tally="pytest: счётчик не разобран"

if [[ ${#FAILED[@]} -eq 0 ]]; then
  line="GATE OK  ruff·format·mypy  ${tally}  ${TOTAL}s"
  for note in ${NOTES[@]+"${NOTES[@]}"}; do line+="  [${note}]"; done
  echo "$line"
  if [[ $SHOW_LOG_ON_GREEN -eq 1 ]]; then
    echo "лог: $LOG"
  else
    rm -f "$LOG"
  fi
  exit 0
fi

echo "GATE КРАСНЫЙ: ${FAILED[*]}"
echo
for label in "${FAILED[@]}"; do
  echo "--- $label ---"
  # Тело шага между его маркерами, без служебных строк самого раннера,
  # без полосы прогресса pytest и без блока warnings summary. Без этой
  # чистки `tail` упирается в 34 строки точек, а сам разбор падения не
  # влезает — ровно то, ради чего написан раннер.
  awk -v l="$label" '
    $0 == "===== " l {inside=1; next}
    inside && $0 ~ ("^===== " l " → exit") {inside=0}
    inside
  ' "$LOG" \
  | awk '
    /^[.sFEUxX]+[[:space:]]+\[[[:space:]]*[0-9]+%\]$/ {next}
    /^=+ warnings summary/ {w=1}
    w && /^-- Docs: https:\/\/docs\.pytest\.org/ {w=0; next}
    w {next}
    {print}
  ' \
  | grep -vE '^[[:space:]]*$' | tail -"$EXCERPT_LINES"
  echo
done
echo "полный лог: $LOG"
for note in ${NOTES[@]+"${NOTES[@]}"}; do echo "примечание: $note"; done
exit "${#FAILED[@]}"
