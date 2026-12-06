# hf-sync — GitHub → Hugging Face

Автоматически копирует все публичные репозитории **SakinaDevGroup** с GitHub
на [Hugging Face](https://huggingface.co/SakinaDevGroup): код и файлы всех релизов.

## Как работает

- GitHub Action [`sync.yml`](.github/workflows/sync.yml) запускается **каждые 15 минут**
  (а также вручную и при изменении этого репозитория).
- Скрипт [`sync.py`](sync.py) сам находит все репозитории аккаунта: **новые подхватываются автоматически**.
- Загружается только то, что изменилось: последний коммит и список релизов хранятся
  в файле `.github-sync.json` в каждом репозитории на Hugging Face.
- Файлы релизов попадают в папку `releases/<тег>/`. Удалённые на GitHub файлы удаляются и на HF.
- Если что-то пошло не так, запуск помечается красным, и GitHub присылает письмо.

## Настройки — [`config.json`](config.json)

| Поле | Значение |
|---|---|
| `types` | какие репозитории делать **Space** (страница-витрина), остальные — **Dataset** |
| `exclude` | какие репозитории не копировать |
| `include_forks` | форки, которые всё же копировать (по умолчанию форки пропускаются) |
| `max_asset_mb` | файлы релиза больше этого размера не копируются |

## Ручной запуск

```bash
gh workflow run sync.yml -R SakinaDevGroup/hf-sync
```

Один репозиторий принудительно:

```bash
gh workflow run sync.yml -R SakinaDevGroup/hf-sync -f repo=quran-data -f force=true
```

Секрет `HF_TOKEN` (токен Hugging Face с правом Write) хранится в настройках этого репозитория.
