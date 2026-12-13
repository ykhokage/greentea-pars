# Эксперименты

Запускайте команды из корня проекта. Для длительных серий нужен свободный Docker с доступными CPU 0–5. Сервер работает на CPU 0–2, генератор — на 3–5. Используйте образ из README.

## PARS на свежих измерениях

```bash
python3 pars_live.py --app catalog --gc green --rate 1600 --out results/catalog-live
```

PARS принимает точку после пяти повторов, прошедших SLO. Итог — в `summary.json`.

## Проверки длительности и переносимости

```bash
python3 revision_trials.py window --out results/window
python3 revision_trials.py calibration --out results/calibration
python3 revision_trials.py holdout --out results/sessions
python3 revision_analysis.py --output results/comparison --windows results/window --holdout results/sessions
python3 revision_trials.py confirmation --out results/confirmation --recommendations results/comparison/holdout_scenarios.csv
python3 revision_analysis.py --output results/comparison --windows results/window --holdout results/sessions --confirmation results/confirmation
```

В парной серии 120 запусков. В матрице Sessions 180 запусков на 3 200 и 4 800 запросах/с. На длительное подтверждение идут пять запусков на каждую уникальную рекомендацию. Остановленный `revision_trials.py` можно запустить с тем же `--out`, если исходники, образ и план серии не менялись.

Для сравнения PARS, статики, поиска по стоимости и байесовской стратегии по сохранённой матрице достаточно `python3 revision_analysis.py --output results/comparison`.

Аудит исторических журналов, включая IQR пилотных и пограничных серий и сравнение сборок, использует полный комплект исходных данных. Передайте путь к исходному каталогу `results` через `--historical-root`, путь к архиву с `01_replay_PARS/integrity.json` через `--historical-archive`.
