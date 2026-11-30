# KORVON.SHOP bot

Товары, каталоги и подкаталоги хранятся в GitHub (`catalog/catalog.json`, фото в `catalog/img/`), всё остальное — в Firebase.
Менять товары и каталоги можно только через бота: /menu (администратор и продавцы).

## Переменные (Railway / BotHost)
Обязательные: BOT_TOKEN, FIREBASE_CREDENTIALS_JSON (ключ НОВОГО Firebase), ADMIN_IDS, GH_TOKEN, GH_REPO, PUBLIC_URL
Необязательные: GH_BRANCH (main), OPENROUTER_API_KEY, OPENROUTER_MODEL (openai/gpt-4o-mini), SITE_URL, ANTHROPIC_API_KEY (чат KORVON.SHOP BANK)

GH_TOKEN — fine-grained token, права Contents: Read and write на репозиторий сайта.
Запускайте ровно один экземпляр бота.

## Меню бота
- 📥 Опубликовать данные JSON — импорт резервной копии старого Firebase
- 🆕 Новая публикация — название → ИИ заполняет описание/характеристики/каталог → карточка с кнопками → «Создать»
- 📦 Товары / Мои товары — список, поиск, правка, наличие, удаление
- 📁 Каталоги и подкаталоги — создание, переименование, фото, удаление (админ)

Продавец = пользователь сайта с role=seller, у которого в профиле включены уведомления Telegram (users.telegramChatId).

## Остатки и счётчики
Остатки при заказах уменьшает бот (слушает orders; только заказы, созданные после первого запуска нового бота).
Счётчики просмотров/«в корзину»/рейтинг сайт пишет в stats/productCounters и stats/productRatings, бот раз в 10 минут переносит их в каталог.
