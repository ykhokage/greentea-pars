# Green Tea GC и PARS

Стенд для сравнения двух сборщиков мусора Go при ограничениях CPU и памяти. PARS подбирает конфигурацию, которая укладывается в SLO по задержке, ошибкам и пропускной способности.

## Воспроизвести результаты

Нужен Python 3.10+. Из корня проекта:

```bash
python3 pars_adaptive.py replay
```

Сводка и порядок проверок появятся в `results/replay/`. Измерения для повтора уже лежат в `data/`.

[Экспериментальные данные](data/experiments/README.md) — сводные таблицы, журналы и протоколы всех серий.

## Запустить нагрузку

Нужен Docker с Linux-контейнерами и cgroups v2. Быстрая проверка обоих сборщиков на `scalar`:

```bash
docker build -t greentea-pilot:1.26.8 .
python3 run.py --skip-build --profiles scalar --cpus 1 --ram 128 --rate 200 --warmup 2 --seconds 5 --workers 0 --repeats 1 --out results/smoke
```

Итоговые метрики — в `results/smoke/runs.csv`, исходные записи — в `runs.jsonl` той же папки. Для следующего запуска задайте новую папку через `--out`. В Windows вместо `python3` можно использовать `python`.

[Поиск на свежих замерах и полные серии](docs/experiments.md)
