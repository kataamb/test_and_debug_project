#!/usr/bin/env bash
#set -e

mkdir -p load_test/results
TIMESTAMPS_FILE="load_test/results/timestamps.csv"
echo "run_name,start_ts,end_ts" > "$TIMESTAMPS_FILE"

STABLE_USERS=${1:-30}
# ${1:-40}

run_scenario() {
    local RUN_NAME=$1
    local PROFILE=$2
    local ERROR_RATE=$3

    echo "=========================================="
    echo "Запуск прогона: $RUN_NAME (PROFILE=$PROFILE, ERROR_RATE=$ERROR_RATE, STABLE_USERS=$STABLE_USERS)"
    echo "=========================================="

    # 1. Полная очистка БД и пересоздание стенда
    docker compose -f docker-compose.load.yaml down -v
    docker compose -f docker-compose.load.yaml up -d adverts_db app_test cadvisor prometheus grafana

    echo "Ждем готовности app_test и БД..."
    sleep 10

    # 2. Заливаем одну базовую категорию в БД для создания объявлений
    docker exec adverts_db_load psql -U postgres -d adverts_db -c \
      "INSERT INTO adv_uuid.categories (id, name) VALUES ('11111111-1111-1111-1111-111111111111', 'LoadTestCategory') ON CONFLICT DO NOTHING;"

    # 3. Запускаем фоновый сбор метрик CPU / RAM / Net / Disk через docker stats
    STATS_FILE="load_test/results/${RUN_NAME}_docker_stats.txt"
    : > "$STATS_FILE"
    (
      while true; do
        echo "TS:$(date +%s)" >> "$STATS_FILE"
        docker stats --no-stream --format "{{.Name}}|{{.CPUPerc}}|{{.MemUsage}}|{{.NetIO}}|{{.BlockIO}}" adverts_app_load adverts_db_load >> "$STATS_FILE"
        sleep 2
      done
    ) &
    STATS_PID=$!
    trap "kill $STATS_PID 2>/dev/null || true" EXIT

    START_TS=$(date +%s)

    # 4. Запуск Locust в headless-режиме до завершения LoadTestShape
    PROFILE=$PROFILE ERROR_RATE=$ERROR_RATE STABLE_USERS=$STABLE_USERS \
    docker compose -f docker-compose.load.yaml run --rm --entrypoint locust locust \
      -f /mnt/locust/locustfile.py \
      --host http://app_test:8000 \
      --headless \
      --csv /mnt/locust/results/${RUN_NAME} \
      --only-summary

    END_TS=$(date +%s)
    kill $STATS_PID 2>/dev/null || true
    trap - EXIT

    echo "${RUN_NAME},${START_TS},${END_TS}" >> "$TIMESTAMPS_FILE"
    echo "Прогон $RUN_NAME завершен!"
    sleep 5
}

# 1. Поиск предела (3.a)
#run_scenario "01_step_limit" "step" "0.0"

# 2. Стресс + восстановление (3.b)
run_scenario "02_spike_recovery" "spike" "0.0"

# 3. Стабильная нагрузка без ошибок (3.c)
#run_scenario "03_stable_clean" "stable" "0.0"

# 4. Стабильная нагрузка + 10% ошибок (4)
#run_scenario "04_stable_err10" "stable" "0.1"

# 5. Стабильная нагрузка + 20% ошибок (4)
#run_scenario "05_stable_err20" "stable" "0.2"

echo "ГОТОВО! Результаты в load_test/results/"
