"""Запустить один раз на своём компьютере: получает VK_TOKEN. Пароль никуда не сохраняется."""
from getpass import getpass
from vkpymusic import TokenReceiver

receiver = TokenReceiver(input("Логин ВК: "), getpass("Пароль: "))
if receiver.auth():
    print("\nВставь в .env:\nVK_TOKEN=" + receiver.get_token())
