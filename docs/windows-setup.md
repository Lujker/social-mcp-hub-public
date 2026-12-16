# Работа с Social MCP Hub из Windows

## Нативная установка

Проверено на Windows 10 Enterprise LTSC x64 (build 19044) под локальной учётной записью. Панель и шлюз работают на Windows без WSL. Для запуска установки откройте Windows PowerShell 5.1 с правами регистрации задач. Используйте локальный NTFS, Git и актуальную версию uv в PATH. В каталоге исходников выполните:

```powershell
powershell.exe -NoProfile -ExecutionPolicy RemoteSigned -File .\scripts\install-windows.ps1
```

Установщик использует Python 3.14.7, зависимости из `uv.lock` и устанавливает Telegram-коннектор. Он создаёт приватные каталоги текущего пользователя, пароль и MCP-токен. Задачи Планировщика `Social MCP Hub Gateway` и `Social MCP Hub Panel` запускаются при загрузке Windows под тем же пользователем через S4U. Каталог проекта должен оставаться доступным по тому же пути. Повторный запуск сохраняет конфигурацию и секреты. Установщик проверяет вход в панель и её связь со шлюзом.

Откройте **http://127.0.0.1:18881** на самом сервере. Пароль для первого входа можно получить там в PowerShell:

```powershell
Get-Content "$env:USERPROFILE\.config\social-mcp-hub\hub-admin-password"
```

Параметр `-WithClients` устанавливает и подключает Codex и DSH на новом профиле. Существующую пользовательскую конфигурацию клиентов установщик сохраняет.

После входа выберите **Аккаунты → Добавить аккаунт → Telegram**, укажите API ID и API Hash из https://my.telegram.org/apps, отсканируйте QR и при необходимости введите облачный пароль. Дождитесь статуса «Подключён», затем откройте **История действий**. Для повторного запуска после остановки выполните:

```powershell
Start-ScheduledTask -TaskName 'Social MCP Hub Gateway'
Start-ScheduledTask -TaskName 'Social MCP Hub Panel'
Start-Process 'http://127.0.0.1:18881'
```

Откройте Windows PowerShell и введите `codex` или `dsh` для запуска соответствующего TUI. Для ранее установленных клиентов выполните один раз `.\scripts\install-windows-tui.ps1` из корня проекта. Оба клиента получают MCP-сервер `social-hub`. Мост читает отдельный `hub-token` при запуске. Для проверки пустого хаба ожидаются успешная инициализация и ноль инструментов. Личный вход к провайдерам моделей выполняется отдельно.

## Коннекторы на Windows

Для браузерного VK установите дополнительные компоненты. В PATH нужны Git, uv, npm и tar; скрипт проверяет закреплённую версию Telegram MCP и устанавливает `agent-browser`:

```powershell
powershell.exe -NoProfile -ExecutionPolicy RemoteSigned -File .\scripts\install-windows-connectors.ps1
```

MAX входит в зависимости основного установщика. Для WhatsApp соберите отдельный исполняемый файл: нужен Go 1.26 и C-компилятор для cgo и SQLite. В корне проекта выполните:

```powershell
$tools = Join-Path $env:LOCALAPPDATA 'SocialMcpHub\tools'
New-Item -ItemType Directory -Force -Path $tools | Out-Null
Push-Location .\whatsapp
try {
    $env:CGO_ENABLED = '1'
    go build -o (Join-Path $tools 'social-whatsapp.exe') .
    if ($LASTEXITCODE -ne 0) { throw 'WhatsApp build failed' }
} finally {
    Pop-Location
}
```

В панели используйте **Аккаунты** для входа и проверки состояния. Для браузерного VK нужны установленный Edge и доступный рабочий стол Windows.

## Схема с WSL2

Проверенная схема — шлюз, панель и профили Telegram/MAX работают в WSL2. Браузер и агент запускаются в Windows. Панель доступна на `http://127.0.0.1:18881`, единый MCP endpoint — на `http://127.0.0.1:18880/mcp`. Публичный домен, проброс порта на роутере и второй вход в мессенджеры для этой схемы не нужны.

## Установка и запуск в WSL2

В PowerShell проверьте дистрибутив и версию WSL:

```powershell
wsl.exe --version
wsl.exe --list --verbose
$distro = 'Ubuntu-22.04' # подставьте имя своего дистрибутива WSL2
wsl.exe -d $distro -- ps -p 1 -o comm=
```

Для установки служб последняя команда должна показать `systemd`. Если его нет, включите `systemd=true` в разделе `[boot]` файла `/etc/wsl.conf` дистрибутива и перезапустите дистрибутив, предварительно завершив текущие задачи.

Для новой установки перейдите в дистрибутив командой `wsl.exe -d $distro` и выполните [быструю установку](quick-start.md) либо [установку служб в Linux](linux-setup.md). Проект и каталоги состояния должны находиться в домашнем каталоге Linux. Для уже работающего экземпляра используйте те же дистрибутив и учётную запись Linux, в которых он был установлен. Следующие команды относятся только к установке служб.

В PowerShell запустите обе службы и откройте панель:

```powershell
wsl.exe -d $distro -- systemctl --user start social-gateway social-hub-panel
wsl.exe -d $distro -- systemctl --user is-active social-gateway social-hub-panel
Start-Process 'http://127.0.0.1:18881'
```

Пароль панели хранится в `~/.config/social-mcp-hub/hub-admin-password` внутри WSL. После входа откройте **История действий**. В разделе **Аккаунты** дождитесь статуса «Подключён» у нужных профилей.

## Подключение агента из Windows

В Windows-клиенте с поддержкой HTTP MCP добавьте сервер `social-hub` с адресом `http://127.0.0.1:18880/mcp`. Для Codex CLI зарегистрируйте адрес и **имя переменной** один раз в PowerShell:

```powershell
codex mcp add social-hub --url http://127.0.0.1:18880/mcp --bearer-token-env-var SOCIAL_HUB_TOKEN
```

Команда рассчитана на установленный Windows Codex CLI в PATH. Если в этом профиле Codex сервер уже зарегистрирован, проверьте его параметры командой `codex mcp get social-hub`. Для запуска клиента прочитайте токен из своего WSL-сеанса. Значение живёт в окружении дочернего процесса до его завершения:

```powershell
$distro = 'Ubuntu-22.04'
$previousToken = $env:SOCIAL_HUB_TOKEN
try {
    $hubToken = wsl.exe -d $distro --cd '~' --exec cat .config/social-mcp-hub/hub-token
    if ($LASTEXITCODE -ne 0 -or -not $hubToken) { throw 'Не удалось прочитать токен из WSL' }
    $env:SOCIAL_HUB_TOKEN = $hubToken.Trim()
    codex
} finally {
    $env:SOCIAL_HUB_TOKEN = $previousToken
    Remove-Variable hubToken -ErrorAction SilentlyContinue
}
```

Из каталога исходников можно отдельно проверить HTTP-доступ, вход в панель, чтение журнала и обоих подключений с помощью [проверки PowerShell](../scripts/check-windows-wsl.ps1):

```powershell
.\scripts\check-windows-wsl.ps1 -Distro $distro
```

На проверенной машине PowerShell с политикой `RemoteSigned` отказался запускать неподписанный файл прямо из UNC-пути WSL. Если проект лежит в WSL, откройте **корень проекта** в PowerShell и запустите проверенную копию скрипта из локального временного каталога Windows:

```powershell
$check = Join-Path $env:TEMP ("social-check-" + [guid]::NewGuid() + ".ps1")
try {
    Copy-Item -LiteralPath .\scripts\check-windows-wsl.ps1 -Destination $check -ErrorAction Stop
    & $check -Distro $distro
} finally {
    Remove-Item -LiteralPath $check -ErrorAction SilentlyContinue
}
```

Проверка рассчитана на существующие подключения с именами `telegram` и `max`. Она запрашивает информацию о собственном аккаунте и выводит только результат проверки. В журнале появятся операции чтения.

## Остановка и восстановление

Перед остановкой завершите текущую попытку входа и дождитесь ответов на операции. Команда останавливает только службы хаба в выбранном дистрибутиве:

```powershell
wsl.exe -d $distro -- systemctl --user stop social-hub-panel social-gateway
wsl.exe -d $distro -- systemctl --user start social-gateway social-hub-panel
```

После запуска потребуется заново открыть панель её паролем. Профили мессенджеров сохраняются в Linux. Для переноса на другую машину используйте [инструкцию по резервному копированию и восстановлению](linux-setup.md). У одного профиля должен быть один работающий экземпляр коннектора.

## Если Windows не видит службу

1. Сверьте имя дистрибутива и пользователя (`wsl.exe -d $distro -- whoami`). Состояние обеих служб должно быть `active`.
2. Выполните `curl.exe --noproxy "*" -s -o NUL -w "%{http_code}" http://127.0.0.1:18881/`. Ожидается `200`. Для `http://127.0.0.1:18881/api/operations` без входа ожидается `401`.
3. Если внутри WSL панель доступна, а из Windows нет, проверьте доступ Windows к localhost дистрибутива и исключение loopback из прокси. Сохраните привязку шлюза и панели к loopback.
4. Если HTTP доступен, но инструменты ещё не готовы, сверьте статус конкретного подключения в панели. После неизвестного результата отправки сначала проверьте историю нужного чата.

## Результаты ранней проверки нативных компонентов

Рабочую схему проверили на Windows 10 build 19045.6456 с Windows PowerShell 5.1, WSL 3.0.5 и Ubuntu 22.04. Нативный Edge 158 открыл журнал. Windows Codex app-server 0.164.0-alpha.11.1 из расширения VS Code увидел 177 инструментов и вызвал self-info Telegram и MAX через общий endpoint. При отдельной установке на NTFS нативный CPython 3.14.6 установил зависимости шлюза по lock-файлу. Страница панели открылась в изолированном тесте aiohttp. До адаптации пустого хаба получили следующие результаты:

| Компонент | Результат проверки на Windows |
| --- | --- |
| Запуск шлюза | `loop.add_signal_handler` при регистрации обработчиков остановки завершился с `NotImplementedError`. |
| Запись журнала | Открытие файла требует `os.O_NOFOLLOW`; у нативного Python этого флага нет. |
| Коннектор Telegram | Для ревизии `cd8b7ce` нативный Python 3.13.16 установил зависимости и перечислил 140 инструментов с тестовой конфигурацией. Живой вход и чтение этим способом не проверялись. |
| Коннектор MAX | Нативная команда `max-mcp.exe serve` завершилась с `ModuleNotFoundError: fcntl` при импорте хранилища сессий. |
| Запуск подключённых профилей | Конфигурация создаётся под Linux с путями `.venv/bin/...`; для Windows нужны пути `Scripts` и отдельная проверка запуска дочерних процессов. |

Эти результаты относятся к ранней проверке до адаптации нативной установки; текущие проверки перечислены выше. Права 0700/0600 относятся к Linux-пользователям. Windows-пользователь, от имени которого работает дистрибутив, имеет доступ к его файлам.
