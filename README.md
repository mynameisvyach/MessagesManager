# Message Manager

Личный Telegram-бот для бизнес-уведомлений, загрузки медиа в личке и работы с групповыми темами музыки и идей. Команды в личке /give_id, /encrypted_msg, /greetings и /echo. Для доступа используется список ADMIN_ID.

## Установка на Ubuntu с автозапуском

Запустите из терминала от root или от обычного пользователя с правом sudo.

~~~sh
curl -fsSL https://raw.githubusercontent.com/mynameisvyach/MessagesManager/main/install.sh | bash
~~~

Установщик предложит указать путь к готовому config.py или ввести настройки в терминале. Файл MessagesManager.config.py из текущего каталога подхватывается автоматически. Можно также указать путь явно.

~~~sh
curl -fsSL https://raw.githubusercontent.com/mynameisvyach/MessagesManager/main/install.sh | bash -s -- --config /путь/к/MessagesManager.config.py
~~~

Бот устанавливается в /home/TelegramBots/MessagesManager, а зависимости — в его собственное окружение .venv. Для музыки используется Deno 2.3+ или Node.js 22+. Если подходящего рантайма нет, установщик добавит Node.js в .venv. Служба messages-manager.service запускается от владельца каталога установки и включается при загрузке. При новой установке владельцем становится запустивший установщик пользователь. Для обновления повторно выполните ту же команду установки. Установщик загрузит текущую версию, сохранит config.py и базы и перезапустит службу.

~~~sh
systemctl status messages-manager.service
sudo journalctl -u messages-manager.service -f
~~~

Если тот же токен уже используется на другой машине, остановите старый процесс перед установкой.

## Ручной запуск

1. Установите Python 3.12, FFmpeg и FFprobe. Для музыки нужен Deno 2.3+ или Node.js 22+.
2. Положите приватные настройки рядом с main.py под именем config.py. Для настройки с нуля скопируйте config.example.py в config.py. Укажите BOT_TOKEN и ADMIN_ID.
3. Для групповых тем укажите FORUM_CHAT_ID, MUSIC_TOPIC_ID и IDEAS_TOPIC_ID и предоставьте боту права читать сообщения и управлять публикациями. В теме музыки отправьте название и исполнителя, в теме идей можно вызвать /ideas_sync. В этих двух темах принимаются сообщения, отправленные анонимным администратором от имени самой группы.
4. Для уведомлений и автоответов подключите бота к Telegram Business.

~~~sh
python3.12 -m venv .venv
.venv/bin/python -m pip install -r requirements.txt
.venv/bin/python main.py
~~~

При переносе с прежнего процесса остановите его перед запуском. При запуске бот ставит имя Message Manager и очищает короткое и длинное текстовые описания профиля по умолчанию, а также их русскую и английскую версии.

Меню команд в личном чате доступно только пользователям из ADMIN_ID.
Обложки разделов бот отправляет по прямым ссылкам на файлы из design/ в GitHub.

config.py, рабочие базы и логи исключены из Git.

Автор [mynameisvyach](https://github.com/mynameisvyach)
