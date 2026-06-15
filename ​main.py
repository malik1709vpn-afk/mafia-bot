import discord
from discord.ext import commands
from discord import app_commands
import asyncio
import random

# Инициализация интентов бота
intents = discord.Intents.default()
intents.message_content = True
intents.members = True

class MafiaBot(commands.Bot):
    def __init__(self):
        super().__init__(command_prefix="!", intents=intents)
        
    async def setup_hook(self):
        # Регистрация группы команд /мафия
        self.tree.add_command(mafia_group)
        await self.tree.sync()

bot = MafiaBot()

# Внутриигровая база данных валюты (в памяти)
balances = {}

# Глобальное состояние сессии игры Мафия
class MafiaGame:
    def __init__(self, guild):
        self.guild = guild
        self.players = []            # Все участники, вошедшие в лобби
        self.is_lobby = False        # Статус сбора игроков
        self.is_active = False       # Статус активной игры
        self.phase = "Лобби"         # Текущая фаза (Ночь, День, Голосование)
        self.cycle_number = 1        # Номер суток
        
        self.roles = {}              # id игрока -> Название роли
        self.alive_players = []      # Список живых участников (discord.Member)
        self.dead_players = []       # Список погибших участников (discord.Member)
        
        # Ссылки на создаваемые каналы
        self.category = None
        self.ch_game = None
        self.ch_chat = None
        self.ch_mafia = None
        self.ch_dead = None
        
        self.pinned_msg = None       # Закрепленное информационное сообщение
        
        # Ночные выборы ролей
        self.night_actions = {}      # Имя роли -> (Цель-игрок, тип действия)
        self.doctor_last_healed = None  # Кого доктор лечил в прошлую ночь
        self.don_saved_used = False  # Использовано ли спасение Доном
        self.corrupt_target = None   # Игрок, чей голос подменит Коррупционер
        self.corrupt_used = False    # Использована ли способность Коррупционера
        
        # Дневное голосование
        self.nominations = []        # Игроки, выдвинутые на голосование
        self.votes = {}              # id голосующего -> id цели

active_game = None

# База устных вопросов для 5 класса
ORAL_QUESTIONS = [
    {"question": "Математика: Сколько будет 15 умножить на 4?", "answer": "60"},
    {"question": "Русский язык: Какая часть речи отвечает на вопросы 'Кто?' или 'Что?'?", "answer": "Имя существительное"},
    {"question": "Литература: Кто написал знаменитую 'Сказку о рыбаке и рыбке'?", "answer": "А. С. Пушкин"},
    {"question": "География: Какой океан является самым большим на Земле?", "answer": "Тихий океан"},
    {"question": "Биология: С помощью какого органа дыхания рыбы поглощают кислород из воды?", "answer": "Жабры"},
    {"question": "История: Как называли правителей в Древнем Египте?", "answer": "Фараоны"},
    {"question": "Математика: Чему равен периметр квадрата со стороной 6 см?", "answer": "24 см"}
]

# --- ИНТЕРФЕЙС КНОПОК ДЛЯ ЛОББИ ---
class LobbyView(discord.ui.View):
    def __init__(self):
        super().__init__(timeout=120)
        
    @discord.ui.button(label="Войти в игру 🎭", style=discord.ButtonStyle.green, custom_id="join_mafia")
    async def join_button(self, interaction: discord.Interaction, button: discord.ui.Button):
        global active_game
        if not active_game or not active_game.is_lobby:
            await interaction.response.send_message("❌ Лобби уже закрыто или игра началась.", ephemeral=True)
            return
            
        if interaction.user in active_game.players:
            await interaction.response.send_message("❌ Вы уже находитесь в лобби!", ephemeral=True)
            return
            
        active_game.players.append(interaction.user)
        await interaction.response.send_message(f"🎉 {interaction.user.mention} присоединился к игре!", ephemeral=False)

# --- КНОПКИ ДЛЯ НОЧНЫХ И ДНЕВНЫХ ДЕЙСТВИЙ ---
class TargetButton(discord.ui.Button):
    def __init__(self, target, role, action_type="выбор"):
        super().__init__(label=target.display_name, style=discord.ButtonStyle.primary)
        self.target = target
        self.role = role
        self.action_type = action_type
        
    async def callback(self, interaction: discord.Interaction):
        global active_game
        if not active_game or not active_game.is_active:
            await interaction.response.send_message("❌ Игра завершена.", ephemeral=True)
            return
            
        active_game.night_actions[self.role] = (self.target, self.action_type)
        await interaction.response.send_message(f"✅ Ваш выбор принят: Вы выбрали {self.target.display_name}", ephemeral=True)
        self.view.stop()

# --- КНОПКИ ДЛЯ ОБНОВЛЯЕМОГО ГОЛОСОВАНИЯ ---
class VotingView(discord.ui.View):
    def __init__(self, game):
        super().__init__(timeout=45)
        self.game = game
        self.msg = None
        self.setup_buttons()
        
    def setup_buttons(self):
        candidates = self.game.nominations if self.game.nominations else self.game.alive_players
        for c in candidates:
            # Подсчет голосов за кандидата в реальном времени
            v_count = sum(1 for target_id in self.game.votes.values() if target_id == c.id)
            btn = discord.ui.Button(
                label=f"{c.display_name} (Голосов: {v_count})", 
                style=discord.ButtonStyle.danger, 
                custom_id=f"vote_{c.id}"
            )
            btn.callback = self.make_callback(c)
            self.add_item(btn)
            
    def make_callback(self, candidate):
        async def callback(interaction: discord.Interaction):
            if interaction.user not in self.game.alive_players:
                await interaction.response.send_message("❌ Вы не можете голосовать, так как не участвуете или мертвы.", ephemeral=True)
                return
                
            voter_id = interaction.user.id
            target_id = candidate.id
            
            # Логика Коррупционера: изменение чужого голоса
            if self.game.corrupt_target and voter_id == self.game.corrupt_target.id:
                all_candidates = self.game.nominations if self.game.nominations else self.game.alive_players
                target_id = random.choice(all_candidates).id
                await interaction.response.send_message("😈 Ваш голос был изменен вмешательством Коррупционера!", ephemeral=True)
            else:
                await interaction.response.send_message(f"✅ Вы проголосовали за {candidate.display_name}", ephemeral=True)
                
            self.game.votes[voter_id] = target_id
            
            # Обновление кнопок в реальном времени
            self.clear_items()
            self.setup_buttons()
            try:
                await self.msg.edit(view=self)
            except:
                pass
        return callback

# --- КНОПКА ДЛЯ СПАСЕНИЯ ДОНОМ ---
class DonSaveView(discord.ui.View):
    def __init__(self):
        super().__init__(timeout=10)
        self.saved = False
        
    @discord.ui.button(label="ИСПОЛЬЗОВАТЬ СПАСЕНИЕ 🛡️", style=discord.ButtonStyle.success)
    async def save_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        self.saved = True
        await interaction.response.send_message("Вы использовали спасение! Игрок помилован.", ephemeral=True)
        self.stop()

# --- ЛОГИКА ОБНОВЛЕНИЯ ЗАКРЕПЛЕННОГО СООБЩЕНИЯ ---
async def update_pinned_message(game):
    embed = discord.Embed(title=f"🎭 Игра Мафия — Сутки №{game.cycle_number}", color=discord.Color.dark_red())
    embed.add_field(name="📊 Текущая фаза", value=f"**{game.phase}**", inline=False)
    
    alive_str = "\n".join([f"🟢 {p.display_name}" for p in game.alive_players]) if game.alive_players else "Никого"
    dead_str = "\n".join([f"🔴 {p.display_name}" for p in game.dead_players]) if game.dead_players else "Нет выбывших"
    
    embed.add_field(name="👥 Живые игроки:", value=alive_str, inline=True)
    embed.add_field(name="💀 Выбывшие игроки (роли скрыты):", value=dead_str, inline=True)
    
    if not game.pinned_msg:
        game.pinned_msg = await game.ch_game.send(embed=embed)
        try:
            await game.pinned_msg.pin()
        except:
            pass
    else:
        try:
            await game.pinned_msg.edit(embed=embed)
        except:
            pass

# --- РАСПРЕДЕЛЕНИЕ РОЛЕЙ ---
def assign_roles(game):
    players = list(game.players)
    random.shuffle(players)
    
    all_roles = ["Дон Мафии", "Мафиози", "Доктор", "Шериф", "Детектив", "Маньяк", "Шут", "Коррупционер"]
    num_players = len(players)
    
    # Формируем пул ролей под количество игроков
    assigned_roles = random.sample(all_roles, num_players)
    
    # Гарантируем наличие хотя бы одного атакующего мафиози/дона
    if "Дон Мафии" not in assigned_roles and "Мафиози" not in assigned_roles:
        assigned_roles[0] = "Дон Мафии"
        
    for i, player in enumerate(players):
        game.roles[player.id] = assigned_roles[i]
        game.alive_players.append(player)

async def inform_roles(game):
    descriptions = {
        "Дон Мафии": "🔫 Вы — Дон Мафии. Вы выбираете жертву ночью и можете 1 раз за игру спасти игрока от дневной казни.",
        "Мафиози": "🕵️ Вы — Мафиози. Обсуждайте планы в спец-чате и голосуйте за ночное убийство.",
        "Доктор": "👨‍⚕️ Вы — Доктор. Спасайте игроков ночью. Нельзя лечить одного игрока два раза подряд.",
        "Шериф": "🔍 Вы — Шериф. Проверяйте игроков по ночам, чтобы вычислить мафию.",
        "Детектив": "👁️ Вы — Детектив. Раз в 2 ночи вы можете узнать точную роль выбранного игрока.",
        "Маньяк": "💣 Вы — Маньяк. Ваша цель — уничтожить абсолютно всех и остаться единственным выжившим.",
        "Шут": "🃏 Вы — Шут. Вы побеждаете только в том случае, если город казнит вас на дневном голосовании.",
        "Коррупционер": "💰 Вы — Коррупционер. 1 раз за игру вы можете тайно подменить чужой голос на голосовании."
    }
    for player in game.alive_players:
        role = game.roles[player.id]
        desc = descriptions.get(role, "Обычный житель")
        try:
            await player.send(f"🎭 **Ваша секретная роль:** {role}\n{desc}")
        except:
            pass

# --- УДАЛЕНИЕ КАНАЛОВ ---
async def delete_mafia_channels(game):
    try: if game.ch_game: await game.ch_game.delete()
    except: pass
    try: if game.ch_chat: await game.ch_chat.delete()
    except: pass
    try: if game.ch_mafia: await game.ch_mafia.delete()
    except: pass
    try: if game.ch_dead: await game.ch_dead.delete()
    except: pass
    try: if game.category: await game.category.delete()
    except: pass

# --- ФАЗЫ ИГРЫ ---
async def start_night_phase(game):
    game.phase = "Ночь"
    game.night_actions.clear()
    
    # Закрываем дневной чат
    for p in game.alive_players:
        await game.ch_chat.set_permissions(p, send_messages=False)
        
    await update_pinned_message(game)
    await game.ch_game.send(f"🌙 **Наступила ночь {game.cycle_number}!** Сделайте свой выбор в ЛС бота. Время: 60 секунд.")
    
    # Рассылка интерактивных кнопок в ЛС
    for player in game.alive_players:
        role = game.roles[player.id]
        targets = [t for t in game.alive_players if t.id != player.id]
        all_alive = list(game.alive_players)
        
        view = discord.ui.View(timeout=60)
        
        if role in ["Дон Мафии", "Мафиози"]:
            for t in all_alive:
                view.add_item(TargetButton(t, "Мафия", "убить"))
            try: await player.send("🔫 Выберите цель для ночного нападения мафии:", view=view)
            except: pass
            
        elif role == "Доктор":
            valid_targets = [t for t in all_alive if t.id != game.doctor_last_healed]
            for t in valid_targets:
                view.add_item(TargetButton(t, "Доктор", "лечить"))
            try: await player.send("👨‍⚕️ Кого вы будете лечить этой ночью?", view=view)
            except: pass
            
        elif role == "Шериф":
            for t in targets:
                view.add_item(TargetButton(t, "Шериф", "проверить"))
            try: await player.send("🔍 Кого вы хотите проверить на причастность к мафии?", view=view)
            except: pass
            
        elif role == "Детектив":
            if game.cycle_number % 2 != 0:
                for t in targets:
                    view.add_item(TargetButton(t, "Детектив", "узнать_роль"))
                try: await player.send("👁️ Чью точную роль вы хотите раскрыть?", view=view)
                except: pass
            else:
                try: await player.send("👁️ Ночью детектив отдыхает (доступно раз в 2 ночи).")
                except: pass
                
        elif role == "Маньяк":
            for t in targets:
                view.add_item(TargetButton(t, "Маньяк", "убить"))
            try: await player.send("💣 Кого вы хотите ликвидировать этой ночью?", view=view)
            except: pass
            
        elif role == "Коррупционер":
            if not game.corrupt_used:
                for t in targets:
                    view.add_item(TargetButton(t, "Коррупционер", "подкупить"))
                try: await player.send("💰 Чей голос вы хотите фальсифицировать на дневном голосовании?", view=view)
                except: pass
            else:
                try: await player.send("💰 Вы уже израсходовали свой подкуп.")
                except: pass

    # Автоматический таймер ночи
    countdown = 60
    timer_msg = await game.ch_game.send(f"⏳ Времени осталось: {countdown} сек.")
    reminded = False
    
    while countdown > 0:
        await asyncio.sleep(5)
        countdown -= 5
        try: await timer_msg.edit(content=f"⏳ Времени осталось: {countdown} сек.")
        except: pass
        
        if countdown == 30 and not reminded:
            reminded = True
            await game.ch_game.send("⚠️ **Осталось 30 секунд!** Поторопитесь совершить действия в ЛС.")

async def process_night_results(game):
    killed_by_mafia = None
    killed_by_maniac = None
    healed_by_doc = None
    
    if "Мафия" in game.night_actions: killed_by_mafia, _ = game.night_actions["Мафия"]
    if "Доктор" in game.night_actions: 
        healed_by_doc, _ = game.night_actions["Доктор"]
        game.doctor_last_healed = healed_by_doc
    else:
        game.doctor_last_healed = None
        
    if "Маньяк" in game.night_actions: killed_by_maniac, _ = game.night_actions["Маньяк"]
    
    # Проверка Шерифа
    if "Шериф" in game.night_actions:
        sh_target, _ = game.night_actions["Шериф"]
        sheriffs = [p for p in game.alive_players if game.roles[p.id] == "Шериф"]
        if sheriffs:
            t_role = game.roles.get(sh_target.id, "Мирный")
            res = "Является мафией 🔴" if t_role in ["Дон Мафии", "Мафиози"] else "Не является мафией 🟢"
            try: await sheriffs[0].send(f"🔍 Результат проверки {sh_target.display_name}: {res}")
            except: pass
            
    # Проверка Детектива
    if "Детектив" in game.night_actions:
        det_target, _ = game.night_actions["Детектив"]
        detectives = [p for p in game.alive_players if game.roles[p.id] == "Детектив"]
        if detectives:
            t_role = game.roles.get(det_target.id, "Обычный житель")
            try: await detectives[0].send(f"👁️ Секретная роль {det_target.display_name}: **{t_role}**")
            except: pass

    # Действие Коррупционера
    if "Коррупционер" in game.night_actions:
        game.corrupt_target, _ = game.night_actions["Коррупционер"]
        game.corrupt_used = True
    else:
        game.corrupt_target = None

    # Вычисление погибших
    dead_this_night = []
    if killed_by_mafia and killed_by_mafia != healed_by_doc:
        dead_this_night.append(killed_by_mafia)
    if killed_by_maniac and killed_by_maniac != healed_by_doc:
        if killed_by_maniac not in dead_this_night:
            dead_this_night.append(killed_by_maniac)
            
    # Перевод погибших в статус мертвых
    for victim in dead_this_night:
        if victim in game.alive_players:
            game.alive_players.remove(victim)
            game.dead_players.append(victim)
            await game.ch_dead.set_permissions(victim, read_messages=True, send_messages=True)
            await game.ch_chat.set_permissions(victim, read_messages=True, send_messages=False)
            
    return dead_this_night

async def start_day_phase(game, dead_this_night):
    game.phase = "День"
    game.nominations.clear()
    
    # Открываем чат для обсуждений
    for p in game.alive_players:
        await game.ch_chat.set_permissions(p, read_messages=True, send_messages=True)
        
    await update_pinned_message(game)
    await game.ch_game.send(f"☀️ **Наступил день {game.cycle_number}!**")
    await game.ch_chat.send(f"☀️ **Наступил день {game.cycle_number}!** Обсуждение открыто на 120 секунд. Выдвигайте кандидатов командой `/выдвинуть`.")
    
    if dead_this_night:
        names = ", ".join([v.display_name for v in dead_this_night])
        await game.ch_chat.send(f"💀 К несчастью, этой ночью погибли: **{names}** (роли скрыты).")
    else:
        await game.ch_chat.send("🌞 Отличные новости! Этой ночью никто не пострадал.")
        
    await asyncio.sleep(120)
    
    # Закрываем чат перед голосованием
    for p in game.alive_players:
        await game.ch_chat.set_permissions(p, send_messages=False)

async def start_voting_phase(game):
    game.phase = "Голосование"
    game.votes.clear()
    await update_pinned_message(game)
    
    await game.ch_game.send("🗳️ **Началось дневное голосование!** Используйте кнопки для выбора кандидата. Время: 45 секунд.")
    
    v_view = VotingView(game)
    v_view.msg = await game.ch_game.send("Сделайте ваш выбор:", view=v_view)
    
    await asyncio.sleep(45)
    v_view.stop()
    
    if not game.votes:
        await game.ch_game.send("🗳️ Голосование признано несостоявшимся, никто не проголосовал.")
        return
        
    # Подсчет результатов
    counts = {}
    for t_id in game.votes.values():
        counts[t_id] = counts.get(t_id, 0) + 1
        
    max_v = max(counts.values())
    winners = [t_id for t_id, v in counts.items() if v == max_v]
    
    if len(winners) > 1:
        await game.ch_game.send("🗳️ Ничья в голосах! Город не смог договориться, никто не казнен.")
        return
        
    exc_id = winners[0]
    exc_member = next((p for p in game.alive_players if p.id == exc_id), None)
    
    if exc_member:
        # Шанс спасения Доном Мафии
        don = next((p for p in game.alive_players if game.roles[p.id] == "Дон Мафии"), None)
        if don and not game.don_saved_used:
            d_view = DonSaveView()
            try:
                await don.send(f"🛡️ Игрока {exc_member.display_name} собираются казнить. Хотите использовать вето и спасти его?", view=d_view)
                await asyncio.sleep(10)
                d_view.stop()
                if d_view.saved:
                    game.don_saved_used = True
                    await game.ch_game.send(f"👑 **Дон Мафии задействовал спасение!** Казнь отменена, {exc_member.mention} помилован!")
                    return
            except: pass

        # Проверка триггера Шута
        if game.roles[exc_member.id] == "Шут":
            await game.ch_game.send(f"🃏 **Шут одержал триумфальную победу!** {exc_member.mention} успешно спровоцировал город на свою казнь!")
            await end_game_session(game, winner_team="Шут")
            return
            
        game.alive_players.remove(exc_member)
        game.dead_players.append(exc_member)
        await game.ch_dead.set_permissions(exc_member, read_messages=True, send_messages=True)
        await game.ch_game.send(f"⚖️ По решению суда присяжных {exc_member.mention} отправляется на эшафот.")

# --- ОПРЕДЕЛЕНИЕ ТРИГГЕРОВ ПОБЕДЫ ---
def check_victory_conditions(game):
    mafia_count = sum(1 for p in game.alive_players if game.roles[p.id] in ["Дон Мафии", "Мафиози"])
    maniac_count = sum(1 for p in game.alive_players if game.roles[p.id] == "Маньяк")
    town_count = len(game.alive_players) - mafia_count - maniac_count
    
    if len(game.alive_players) == 1 and maniac_count == 1:
        return "Маньяк"
    if mafia_count == 0 and maniac_count == 0:
        return "Мирные"
    if mafia_count >= (len(game.alive_players) / 2) and maniac_count == 0:
        return "Мафия"
    return None

async def end_game_session(game, winner_team):
    await game.ch_game.send(f"🎉 **ИГРА ЗАВЕРШЕНА! ПОБЕДИЛИ: {winner_team.upper()}** 🎉")
    
    # Начисление 1000 ликкеров
    for p in game.players:
        role = game.roles.get(p.id, "")
        win = False
        if winner_team == "Мафия" and role in ["Дон Мафии", "Мафиози"]: win = True
        elif winner_team == "Мирные" and role in ["Доктор", "Шериф", "Детектив", "Коррупционер", "Обычный житель"]: win = True
        elif winner_team == "Маньяк" and role == "Маньяк": win = True
        elif winner_team == "Шут" and role == "Шут": win = True
        
        if win:
            balances[p.id] = balances.get(p.id, 0) + 1000
            try: await p.send("💰 Победа! Вам начислено **1000 ликкеров**.")
            except: pass

    # Раскрытие ролей
    summary = [f"• {p.display_name}: **{game.roles.get(p.id, 'Обычный житель')}**" for p in game.players]
    embed = discord.Embed(title="📊 Раскрытие ролей всех участников", description="\n".join(summary), color=discord.Color.purple())
    await game.ch_game.send(embed=embed)
    
    await game.ch_game.send("🧹 Игровые комнаты автоматически аннулируются через 20 секунд.")
    await asyncio.sleep(20)
    
    global active_game
    await delete_mafia_channels(game)
    active_game = None

# --- ГЛАВНЫЙ ИГРОВОЙ ДВИЖОК ---
async def game_main_loop(game):
    game.is_lobby = False
    game.is_active = True
    
    # Автоматическое создание категорий и каналов
    game.category = await game.guild.create_category("🎪 МАФИЯ ИГРА")
    game.ch_game = await game.guild.create_text_channel("мафия-игра", category=game.category)
    game.ch_chat = await game.guild.create_text_channel("мафия-чат", category=game.category)
    game.ch_mafia = await game.guild.create_text_channel("мафия-мафия", category=game.category)
    game.ch_dead = await game.guild.create_text_channel("мафия-мёртвые", category=game.category)
    
    # Скрытие каналов от всех по умолчанию
    await game.ch_game.set_permissions(game.guild.default_role, read_messages=False)
    await game.ch_chat.set_permissions(game.guild.default_role, read_messages=False)
    await game.ch_mafia.set_permissions(game.guild.default_role, read_messages=False)
    await game.ch_dead.set_permissions(game.guild.default_role, read_messages=False)

    assign_roles(game)
    await inform_roles(game)
    
    # Тонкая настройка прав для участников
    for p in game.players:
        await game.ch_game.set_permissions(p, read_messages=True, send_messages=False)
        await game.ch_chat.set_permissions(p, read_messages=True, send_messages=False)
        await game.ch_dead.set_permissions(p, read_messages=False)
        
        role = game.roles[p.id]
        if role in ["Дон Мафии", "Мафиози"]:
            await game.ch_mafia.set_permissions(p, read_messages=True, send_messages=True)
        else:
            await game.ch_mafia.set_permissions(p, read_messages=False)

    await update_pinned_message(game)
    
    while game.is_active:
        winner = check_victory_conditions(game)
        if winner:
            await end_game_session(game, winner)
            return
            
        await start_night_phase(game)
        dead_this_night = await process_night_results(game)
        
        winner = check_victory_conditions(game)
        if winner:
            await end_game_session(game, winner)
            return
            
        await start_day_phase(game, dead_this_night)
        await start_voting_phase(game)
        
        game.cycle_number += 1

# --- РЕГИСТРАЦИЯ КОМАНД BOT SLASН ---
class MafiaGroup(app_commands.Group, name="мафия", description="Управление игровым режимом Мафия"):
    pass

mafia_group = MafiaGroup()

@mafia_group.command(name="старт", description="Инициировать сбор лобби игры Мафия")
async def mafia_start(interaction: discord.Interaction):
    global active_game
    if active_game:
        await interaction.response.send_message("❌ На сервере уже развернута игра или открыто лобби!", ephemeral=True)
        return
        
    active_game = MafiaGame(interaction.guild)
    active_game.is_lobby = True
    
    view = LobbyView()
    embed = discord.Embed(
        title="🎭 Открыт набор в игру Мафия!", 
        description="Кликните на зеленую кнопку для входа.\n⏳ Время сбора: **2 минуты**.\n👥 Лимит: минимум **5 участников**.", 
        color=discord.Color.green()
    )
    await interaction.response.send_message(embed=embed, view=view)
    
    await asyncio.sleep(120)
    
    if not active_game or not active_game.is_lobby:
        return
        
    if len(active_game.players) < 5:
        await interaction.channel.send(f"❌ Старт отменен. Набрано недостаточно участников ({len(active_game.players)}/5).")
        active_game = None
    else:
        await interaction.channel.send("🚀 Минимальное лобби укомплектовано. Создаем игровую сессию...")
        bot.loop.create_task(game_main_loop(active_game))

@mafia_group.command(name="стоп", description="Экстренный сброс игровой сессии (только модераторы)")
async def mafia_stop(interaction: discord.Interaction):
    global active_game
    if not interaction.user.guild_permissions.manage_channels:
        await interaction.response.send_message("❌ Доступ заблокирован: Требуются права модератора.", ephemeral=True)
        return
        
    if not active_game:
        await interaction.response.send_message("❌ Сессия игры не обнаружена.", ephemeral=True)
        return
        
    await interaction.response.send_message("🚨 Модератор применил экстренную остановку. Стираем каналы...", ephemeral=False)
    if active_game.is_active:
        await delete_mafia_channels(active_game)
    active_game = None

@mafia_group.command(name="правила", description="Инструкция к игре и описание ролей")
async def mafia_rules(interaction: discord.Interaction):
    embed = discord.Embed(title="📜 Мафия: Права и Описание Ролей", color=discord.Color.blue())
    embed.add_field(name="🔫 Дон Мафии", value="Убивает ночью. Способен 1 раз за игровой раунд спасти любого игрока от казни.", inline=False)
    embed.add_field(name="🕵️ Мафиози", value="Участвует в ночных убийствах и тайном мафия-чате.", inline=False)
    embed.add_field(name="👨‍⚕️ Доктор", value="Лечит ночью (не имеет права спасать себя два раза подряд).", inline=False)
    embed.add_field(name="🔍 Шериф", value="Ночью проверяет принадлежность игрока к преступному синдикату.", inline=False)
    embed.add_field(name="👁️ Детектив", value="Раз в 2 ночи с точностью до роли сканирует игрока.", inline=False)
    embed.add_field(name="💣 Маньяк", value="Одиночка. Побеждает, уничтожив абсолютно всех.", inline=False)
    embed.add_field(name="🃏 Шут", value="Выигрывает, если город проголосует против него и казнит днём.", inline=False)
    embed.add_field(name="💰 Коррупционер", value="1 раз за игру подменяет голос выбранного человека на случайный.", inline=False)
    await interaction.response.send_message(embed=embed)

@mafia_group.command(name="кик", description="Исключить участника из лобби до начала игры (только модераторы)")
@app_commands.describe(игрок="Кого необходимо кикнуть")
async def mafia_kick(interaction: discord.Interaction, игрок: discord.Member):
    global active_game
    if not interaction.user.guild_permissions.manage_channels:
        await interaction.response.send_message("❌ Недостаточно прав.", ephemeral=True)
        return
        
    if not active_game or not active_game.is_lobby:
        await interaction.response.send_message("❌ Механика исключения доступна только внутри лобби.", ephemeral=True)
        return
        
    if игрок in active_game.players:
        active_game.players.remove(игрок)
        await interaction.response.send_message(f"🚫 Модератор удалил {игрок.mention} из лобби ожидания.")
    else:
        await interaction.response.send_message("❌ Пользователь не найден внутри лобби.", ephemeral=True)

@bot.tree.command(name="выдвинуть", description="Номинировать кандидата на городскую казнь (только днем)")
@app_commands.describe(игрок="Имя кандидата")
async def nominate_player(interaction: discord.Interaction, игрок: discord.Member):
    global active_game
    if not active_game or not active_game.is_active:
        await interaction.response.send_message("❌ Игра в данный момент не активна.", ephemeral=True)
        return
    if active_game.phase != "День":
        await interaction.response.send_message("❌ Выдвижение кандидатов допустимо строго во время Дня!", ephemeral=True)
        return
    if interaction.user not in active_game.alive_players:
        await interaction.response.send_message("❌ Вы не можете влиять на голосование, так как мертвы.", ephemeral=True)
        return
    if игрок not in active_game.alive_players:
        await interaction.response.send_message("❌ Данный игрок уже мертв или не участвует.", ephemeral=True)
        return
    if игрок in active_game.nominations:
        await interaction.response.send_message("❌ Данная кандидатура уже находится в списке голосования.", ephemeral=True)
        return
        
    active_game.nominations.append(игрок)
    await interaction.response.send_message(f"📢 {interaction.user.mention} выдвинул {игрок.mention} на голосование!")
    await active_game.ch_chat.send(f"⚠️ Внимание! Игрок **{игрок.display_name}** официально добавлен в список подозреваемых.")

# --- АНИМАЦИЯ БОЕВ С ПОСТЕПЕННЫМ ВЫВОДОМ СТРОК ---
@bot.tree.command(name="бой", description="Инициировать поединок на арене")
@app_commands.describe(ставка="Размер ставки (0 если бой бесплатный)")
async def combat_fight(interaction: discord.Interaction, ставка: int = 0):
    if 💥 ставка < 0:
        await interaction.response.send_message("❌ Ставка не может быть меньше нуля!", ephemeral=True)
        return
        
    user_id = interaction.user.id
    
    # Проверка валюты только при ставке > 0
    if ставка > 0:
        balance = balances.get(user_id, 0)
        if balance < ставка:
            await interaction.response.send_message(f"❌ Недостаточно средств на балансе! Ваш текущий счет: {balance} ликкеров.", ephemeral=True)
            return
        balances[user_id] -= ставка

    await interaction.response.send_message("⚔️ Инициализация бойцов Арены...")
    msg = await interaction.original_response()
    
    opponents = ["Теневой Сталкер", "Железный Колосс", "Легендарный Дракон", "Адский Зверь"]
    p1 = interaction.user.display_name
    p2 = random.choice(opponents)
    
    hp1, hp2 = 600, 600
    
    lines = [f"🏟️ На Великую Арену вступают: **{p1}** против **{p2}**!\n"]
    await msg.edit(content="".join(lines))
    await asyncio.sleep(2)
    
    while hp1 > 0 and hp2 > 0:
        # Случайный выбор атакующего на каждом ходу
        if random.choice([True, False]):
            attacker, defender = p1, p2
            dmg = random.randint(50, 140)
            hp2 = max(0, hp2 - dmg)
            rem_hp = hp2
        else:
            attacker, defender = p2, p1
            dmg = random.randint(50, 140)
            hp1 = max(0, hp1 - dmg)
            rem_hp = hp1
            
        # Постепенное дополнение строк без удаления старых
        lines.append(f"⚔️ {attacker} атакует {defender}\n")
        lines.append(f"💥 {defender} получает {dmg} урона\n")
        lines.append(f"❤️ Осталось {rem_hp} HP\n\n")
        
        await msg.edit(content="".join(lines))
        await asyncio.sleep(2)

    # Выдача результатов
    if hp1 > 0:
        lines.append(f"🏆 **Победу одержал {p1}!**")
        if ставка > 0:
            reward = ставка * 2
            balances[user_id] = balances.get(user_id, 0) + reward
            lines.append(f"\n💰 Ваш выигрыш составил: **{reward} ликкеров**.")
    else:
        lines.append(f"💀 **{p2} сокрушил оппонента! Победа за ним.**")
        if ставка > 0:
            lines.append(f"\n💸 Вы потеряли вашу ставку в размере **{ставка} ликкеров**.")
            
    await msg.edit(content="".join(lines))

# --- ДОПОЛНИТЕЛЬНЫЕ КОМАНДЫ И ВИКТОРЫ ---
@bot.tree.command(name="команды", description="Отобразить расширенный список всех доступных команд")
async def help_commands(interaction: discord.Interaction):
    embed = discord.Embed(title="🤖 Информационное меню команд бота", color=discord.Color.purple())
    embed.add_field(
        name="🎭 Функционал режима «Мафия»", 
        value="• `/мафия старт` — Активировать лобби набора игроков (от 5 человек, 2 минуты).\n• `/мафия стоп` — Аварийно закрыть игру с очисткой комнат (для модераторов).\n• `/мафия правила` — Справка по правилам и механикам ролей.\n• `/мафия кик` — Принудительно выгнать пользователя из лобби (для модераторов).\n• `/выдвинуть` — Номинировать игрока на дневную казнь.", 
        inline=False
    )
    embed.add_field(
        name="⚔️ Боевая Система Арены", 
        value="• `/бой [ставка]` — Запустить симуляцию боя с постепенной анимацией. Если ставка не указана, бой пройдет бесплатно (ставка = 0).", 
        inline=False
    )
    embed.add_field(
        name="📚 Викторина и Прочее", 
        value="• `/вопросы` — Сгенерировать список устных вопросов для 5 класса.\n• `/баланс` — Посмотреть остаток ликкеров на счете.", 
        inline=False
    )
    await interaction.response.send_message(embed=embed)

@bot.tree.command(name="вопросы", description="Сформировать устные вопросы для учеников 5 класса")
async def show_oral_questions(interaction: discord.Interaction):
    embed = discord.Embed(title="📚 Подборка устных вопросов (5 класс)", color=discord.Color.orange())
    for idx, item in enumerate(ORAL_QUESTIONS, start=1):
        embed.add_field(
            name=f"Вопрос №{idx}", 
            value=f"❓ {item['question']}\n||💡 Словесный ответ: {item['answer']}||", 
            inline=False
        )
    await interaction.response.send_message(embed=embed)

@bot.tree.command(name="баланс", description="Показать ваш кошелек ликкеров")
async def check_user_balance(interaction: discord.Interaction):
    bal = balances.get(interaction.user.id, 0)
    await interaction.response.send_message(f"💰 Ваш кошелек: **{bal} ликкеров**.")

# Токен вставьте непосредственно перед запуском
# bot.run("ВАШ_ТОКЕН")

