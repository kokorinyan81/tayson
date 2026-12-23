# мини-Тайсон

Личный Telegram-бот проверяет Gmail на важные письма и календарь Google на ближайшие события. Команды Telegram обрабатываются постоянно, а почта и календарные напоминания работают отдельными фоновыми задачами. События календаря создаются командой `/schedule`; напоминания отправляются за 7, 3, 1 день и в день события. Голосовая генерация не используется.

## Настройка

Создайте `.env` на основе `.env.example`. Заполните существующие Gmail, Gemini и Telegram настройки, а также:

- `GOOGLE_OAUTH_CLIENT_ID`, `GOOGLE_OAUTH_CLIENT_SECRET`, `GOOGLE_OAUTH_REFRESH_TOKEN`
- `CALENDAR_TIMEZONE` — IANA часовой пояс, например `Europe/Prague` или `America/New_York`
- `GOOGLE_CALENDAR_ID` — `primary` или ID календаря
- `EMAIL_POLL_INTERVAL_SECONDS` (по умолчанию 900) и `CALENDAR_POLL_INTERVAL_SECONDS` (по умолчанию 60)
- `QUIET_HOURS_START` и `QUIET_HOURS_END` — тихие часы в формате `ЧЧ:ММ` по `CALENDAR_TIMEZONE` (по умолчанию `00:00`–`06:30`). Обе переменные можно оставить пустыми, чтобы отключить тихие часы; задавать только одну или указывать некорректное время нельзя.

Установите зависимости:

```bash
python3 -m venv .venv
source .venv/bin/activate
python -m pip install -r requirements.txt
```

### OAuth Google Calendar (один раз)

1. В Google Cloud включите **Google Calendar API** и создайте OAuth Client ID типа **Desktop app**. Настройте экран согласия и добавьте свой Google аккаунт в тестовые пользователи, если приложение в режиме тестирования. Для постоянной работы помните: refresh token внешнего приложения в режиме Testing обычно истекает через 7 дней; переведите consent screen в Production (или используйте внутреннее Workspace-приложение).
2. Заполните `GOOGLE_OAUTH_CLIENT_ID` и `GOOGLE_OAUTH_CLIENT_SECRET` в `.env` на компьютере с браузером.
3. Запустите `python google_calendar_auth.py`, подтвердите доступ к календарю и скопируйте выведенный refresh token в `GOOGLE_OAUTH_REFRESH_TOKEN`.
4. Перенесите секреты в защищенные переменные окружения Azure или в закрытый `.env` на VM. Не добавляйте `.env` или refresh token в Git.

Разрешение OAuth — `calendar.events`: оно используется для чтения предстоящих событий и создания новых. Telegram-команды привязки аккаунта нет; обработчик принимает личные сообщения только от `TELEGRAM_CHAT_ID`.

## Запуск и проверка

Первый запуск почтового курсора (не анализирует архив):

```bash
python tayson_mail.py --init
```

Тестовая отправка текста в Telegram:

```bash
python tayson_mail.py --test
```

Обычный запуск работает постоянно:

```bash
python tayson_mail.py
```

В меню бота доступны две кнопки: «По описанию» — опишите событие обычным текстом для разбора Gemini, «Вручную» — пошагово укажите название, дату (`ГГГГ-ММ-ДД`), время (`ЧЧ:ММ`) и тип (экзамен, встреча, личное, другое). Оба варианта покажут сводку и запросят подтверждение; событие длится один час. В любой момент ввод можно отменить командой `/cancel` или кнопкой «Отменить ввод»; на сводке доступна кнопка «Отмена». Дата и время трактуются в `CALENDAR_TIMEZONE`.

Можно также отправить `/schedule <текст события>`, например `/schedule завтра в 14:30 экзамен по линейной алгебре`. Gemini извлечёт поля события с учётом текущей даты и часового пояса; если данных недостаточно или они неоднозначны, бот попросит уточнение. Перед записью в календарь бот всегда показывает сводку и запрашивает подтверждение. Дата и время в прошлом не создаются — уточните дату или год.

Команда `/schedule` зарегистрирована в меню команд Telegram: при вводе `/` появится подсказка, а по мере набора `/s` Telegram предложит подходящую команду. Если клавиатура выбора ещё не отображается, отправьте `/start`.

Письма проверяются сразу после старта, затем с заданным интервалом. Напоминания проверяются раз в минуту по умолчанию. В тихие часы фоновые уведомления почты и календаря приостанавливаются; после окончания интервала отложенные письма и актуальные напоминания проверяются без ожидания следующего полного периода опроса. Прямые команды боту и ручной `--test` продолжают работать. Отправленные напоминания сохраняются в `calendar_reminders.sqlite3`, повторные опросы их не дублируют. Не удаляйте эту базу, если хотите сохранить историю дедупликации.

## Постоянная работа на Azure Linux VM через systemd

Отключите прежнюю задачу/cron, чтобы не запускать второй экземпляр. Установите проект на VM, настройте `.env` и зависимости, затем создайте `/etc/systemd/system/tayson.service` (замените пользователя и пути):

```ini
[Unit]
Description=Tayson mail and calendar bot
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
User=azureuser
WorkingDirectory=/opt/tayson
EnvironmentFile=/opt/tayson/.env
ExecStart=/opt/tayson/.venv/bin/python /opt/tayson/tayson_mail.py
Restart=always
RestartSec=10

[Install]
WantedBy=multi-user.target
```

Каталог проекта должен быть доступен `azureuser` для записи `state.json`, SQLite-файла и логов. Защитите файл с секретами и запустите службу:

```bash
sudo chown -R azureuser:azureuser /opt/tayson
sudo chown root:azureuser /opt/tayson/.env
sudo chmod 640 /opt/tayson/.env
sudo systemctl daemon-reload
sudo systemctl enable --now tayson
sudo systemctl status tayson
journalctl -u tayson -f
```

Логи приложения пишутся в `tayson.log`; stdout/stderr также доступны через `journalctl`. Храните `state.json` и `calendar_reminders.sqlite3` на постоянном диске VM и включите резервное копирование.

## Локальные тесты

```bash
python -m unittest discover -s tests -v
```

## Структура кода

`tayson_mail.py` — совместимая точка входа для запуска и импорта. Реализация разделена в `tayson_app/` по зонам ответственности: `settings.py` — конфигурация и тихие часы, `mail.py` — Gmail и курсор, `calendar_service.py` и `scheduling.py` — календарь и разбор события, `telegram_bot.py` — команды и диалог, `workers.py` — фоновые задачи, `logging_utils.py` — логирование и маскирование ошибок, `runtime.py` — CLI и блокировка единственного экземпляра.
