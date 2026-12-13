"""Клоп для Discord: музыка из ВК в голосовом канале и ИИ-ответы на упоминание."""
import asyncio
import collections
import os
import shutil
import tempfile
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import discord
import edge_tts
import imageio_ffmpeg
import requests
from discord import app_commands
from dotenv import load_dotenv
from vkpymusic import Service, VkMobileClient

load_dotenv()
DISCORD_TOKEN = os.environ["DISCORD_TOKEN"]
VK_TOKEN = os.environ["VK_TOKEN"]
GROQ_API_KEY = os.environ.get("GROQ_API_KEY")
MODEL = os.environ.get("TEXT_MODEL", "openai/gpt-oss-120b")
GUILD_ID = os.environ.get("GUILD_ID")
FFMPEG = shutil.which("ffmpeg") or imageio_ffmpeg.get_ffmpeg_exe()
TTS_VOICE = os.environ.get("TTS_VOICE", "ru-RU-DmitryNeural")
PROMPT = ("Тебя зовут Клоп, ты свой человек в компании в Discord. Говори на «ты», живо и коротко, "
          "обычно одна-три фразы. Если чего-то не знаешь, так и скажи.")

vk = Service(VkMobileClient.user_agent, VK_TOKEN)
queues = collections.defaultdict(collections.deque)  # сервер -> треки
locks = collections.defaultdict(asyncio.Lock)
history = collections.defaultdict(lambda: collections.deque(maxlen=12))  # канал -> реплики

intents = discord.Intents.default()
client = discord.Client(intents=intents, allowed_mentions=discord.AllowedMentions.none())
tree = app_commands.CommandTree(client)


def label(song):
    return discord.utils.escape_markdown(f"{song.artist} — {song.title}")


async def play_next(guild):
    async with locks[guild.id]:
        voice = guild.voice_client
        if not voice or voice.is_playing() or voice.is_paused():
            return
        loop = asyncio.get_running_loop()
        while queues[guild.id]:
            song = queues[guild.id].popleft()

            def after(error):
                if error:
                    print("Ошибка воспроизведения:", error)
                asyncio.run_coroutine_threadsafe(play_next(guild), loop)

            try:
                source = discord.FFmpegOpusAudio(
                    song.url, executable=FFMPEG,
                    before_options=f'-user_agent "{vk.user_agent}" -reconnect 1 '
                                   "-reconnect_streamed 1 -reconnect_delay_max 5",
                    options="-vn")
                voice.play(source, after=after)
                return
            except Exception as error:
                print("Не получилось включить трек:", error)


def same_channel(interaction):
    voice = interaction.guild.voice_client
    state = interaction.user.voice
    return bool(voice and state and state.channel == voice.channel)


@tree.command(name="play", description="Найти трек в ВК и включить в голосовом канале")
@app_commands.guild_only()
async def play(interaction: discord.Interaction, query: str):
    state = interaction.user.voice
    if not state or not state.channel:
        return await interaction.response.send_message("Сначала зайди в голосовой канал.", ephemeral=True)
    if interaction.guild.voice_client and not same_channel(interaction):
        return await interaction.response.send_message("Я уже играю в другом канале.", ephemeral=True)
    await interaction.response.defer()
    try:
        songs = await asyncio.to_thread(vk.search_songs_by_text, query, 5)
    except Exception as error:
        print("ВК:", error)
        return await interaction.followup.send("ВК не ответил или не принял токен. Подробности в консоли.")
    song = next((s for s in songs if s.url), None)
    if not song:
        return await interaction.followup.send("Ничего не нашёл (или трек недоступен).")
    try:
        if not interaction.guild.voice_client:
            await state.channel.connect(self_deaf=True)
    except Exception as error:
        print("Голос:", error)
        return await interaction.followup.send("Не смог зайти в канал. Проверь права Connect и Speak.")
    queues[interaction.guild.id].append(song)
    await interaction.followup.send(f"🎵 Добавил: {label(song)}")
    await play_next(interaction.guild)


async def control(interaction, action, reply):
    if not same_channel(interaction):
        return await interaction.response.send_message("Зайди в тот же голосовой канал.", ephemeral=True)
    if action == "stop":
        queues[interaction.guild.id].clear()
        await interaction.response.send_message(reply)
        return await interaction.guild.voice_client.disconnect()
    getattr(interaction.guild.voice_client, action)()
    await interaction.response.send_message(reply)


@tree.command(name="skip", description="Следующий трек")
@app_commands.guild_only()
async def skip(interaction: discord.Interaction):
    if not same_channel(interaction):
        return await interaction.response.send_message("Зайди в тот же голосовой канал.", ephemeral=True)
    interaction.guild.voice_client.stop()  # after() сам включит следующий
    await interaction.response.send_message("⏭ Дальше")


@tree.command(name="pause", description="Пауза")
@app_commands.guild_only()
async def pause(interaction: discord.Interaction):
    await control(interaction, "pause", "⏸ Пауза")


@tree.command(name="resume", description="Продолжить")
@app_commands.guild_only()
async def resume(interaction: discord.Interaction):
    await control(interaction, "resume", "▶️ Играю дальше")


@tree.command(name="stop", description="Очистить очередь и выйти из канала")
@app_commands.guild_only()
async def stop(interaction: discord.Interaction):
    await control(interaction, "stop", "⏹ Ушёл")


@tree.command(name="queue", description="Что в очереди")
@app_commands.guild_only()
async def show_queue(interaction: discord.Interaction):
    songs = list(queues[interaction.guild.id])[:10]
    text = "\n".join(f"{i}. {label(s)}" for i, s in enumerate(songs, 1))
    await interaction.response.send_message(text[:2000] or "Очередь пустая.")


def ask_ai(messages):
    r = requests.post("https://api.groq.com/openai/v1/chat/completions",
                      headers={"Authorization": f"Bearer {GROQ_API_KEY}"},
                      json={"model": MODEL, "messages": messages}, timeout=60)
    r.raise_for_status()
    return r.json()["choices"][0]["message"]["content"]


@tree.command(name="ask", description="Спросить Клопа: ответит голосом в канале")
@app_commands.guild_only()
async def ask(interaction: discord.Interaction, question: str):
    state = interaction.user.voice
    if not GROQ_API_KEY:
        return await interaction.response.send_message("Не задан GROQ_API_KEY.", ephemeral=True)
    if not state or not state.channel:
        return await interaction.response.send_message("Сначала зайди в голосовой канал.", ephemeral=True)
    if interaction.guild.voice_client and not same_channel(interaction):
        return await interaction.response.send_message("Я сейчас в другом канале.", ephemeral=True)
    await interaction.response.defer()
    chat = history[interaction.channel_id]
    chat.append({"role": "user", "content": f"{interaction.user.display_name}: {question}"})
    try:
        answer = await asyncio.to_thread(ask_ai, [{"role": "system", "content": PROMPT}, *chat])
    except Exception as error:
        print("ИИ:", error)
        return await interaction.followup.send("Что-то я туплю, спроси чуть позже.")
    chat.append({"role": "assistant", "content": answer})
    await interaction.followup.send(answer[:2000])
    try:
        fd, path = tempfile.mkstemp(suffix=".mp3")
        os.close(fd)
        await edge_tts.Communicate(answer[:1000], TTS_VOICE).save(path)
        async with locks[interaction.guild.id]:
            voice = interaction.guild.voice_client or await state.channel.connect(self_deaf=True)
            if voice.is_playing() or voice.is_paused():  # музыку не перебиваем
                return os.remove(path)
            loop = asyncio.get_running_loop()

            def after(error):
                os.remove(path)
                asyncio.run_coroutine_threadsafe(play_next(interaction.guild), loop)

            voice.play(discord.FFmpegOpusAudio(path, executable=FFMPEG), after=after)
    except Exception as error:
        print("Озвучка:", error)


@client.event
async def on_message(message):
    if not GROQ_API_KEY or message.author.bot or client.user not in message.mentions:
        return
    text = message.content.replace(f"<@{client.user.id}>", "").strip() or "привет"
    chat = history[message.channel.id]
    chat.append({"role": "user", "content": f"{message.author.display_name}: {text}"})
    try:
        async with message.channel.typing():
            answer = await asyncio.to_thread(ask_ai, [{"role": "system", "content": PROMPT}, *chat])
    except Exception as error:
        print("ИИ:", error)
        return await message.reply("Что-то я туплю, спроси чуть позже.")
    chat.append({"role": "assistant", "content": answer})
    await message.reply(answer[:2000])


@client.event
async def setup_hook():
    if GUILD_ID:  # на одном сервере команды появляются сразу
        guild = discord.Object(id=int(GUILD_ID))
        tree.copy_global_to(guild=guild)
        await tree.sync(guild=guild)
    else:
        await tree.sync()


@client.event
async def on_ready():
    print("Запущен как", client.user)


class Health(BaseHTTPRequestHandler):
    """Render ждёт, что веб-сервис отвечает по HTTP."""

    def do_GET(self):
        self.send_response(200)
        self.end_headers()
        self.wfile.write(b"ok")

    def log_message(self, *args):
        pass


if os.environ.get("PORT"):
    server = ThreadingHTTPServer(("0.0.0.0", int(os.environ["PORT"])), Health)
    threading.Thread(target=server.serve_forever, daemon=True).start()

client.run(DISCORD_TOKEN)
