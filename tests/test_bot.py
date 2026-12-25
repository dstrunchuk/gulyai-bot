"""Offline handler tests; no Telegram network or Supabase."""
import os,sys,unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock
sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
os.environ["TOKEN"]="123456:offline-test-token"
import bot
from invite_sign import create_invite

def person(uid,username="test"):
    return SimpleNamespace(id=uid,username=username,first_name="Тест",full_name="Тест")
def message(text="тест"):
    return SimpleNamespace(text=text,reply_text=AsyncMock(),reply_to_message=None,chat=SimpleNamespace(type="private"))
def context():
    return SimpleNamespace(args=[],user_data={},bot=SimpleNamespace(id=123456,send_message=AsyncMock(),get_chat=AsyncMock(return_value=person(1,"one"))))
def update(uid,text="тест"):
    return SimpleNamespace(effective_user=person(uid),effective_chat=SimpleNamespace(type="private"),message=message(text))
def query_update(uid,data):
    u=update(uid);u.callback_query=SimpleNamespace(from_user=person(uid,"two"),data=data,message=message(),answer=AsyncMock(),edit_message_reply_markup=AsyncMock());return u

class Tests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.original_exchange=bot.can_exchange;bot.can_exchange=AsyncMock(return_value=True)
    async def asyncTearDown(self):
        bot.can_exchange=self.original_exchange
    async def test_start_shortcut_tip(self):
        u=update(2);await bot.start(u,context())
        self.assertIn("главный экран",u.message.reply_text.call_args.args[0])
    async def test_support_reply(self):
        c=context();u=update(2,"Помогите")
        await bot.support(u,c)
        call=c.bot.send_message.call_args.kwargs
        self.assertEqual(call["chat_id"],bot.ADMIN_ID)
        self.assertIn("ID: 2\n",call["text"])
        admin=update(bot.ADMIN_ID,"Вот ответ")
        admin.message.reply_to_message=SimpleNamespace(from_user=person(c.bot.id),text=call["text"])
        await bot.admin_text(admin,c)
        self.assertEqual(c.bot.send_message.call_args.kwargs,{"chat_id":2,"text":"Вот ответ"})
    async def test_admin_guard(self):
        c=context();u=query_update(12,"confirm_broadcast")
        c.user_data["pending_broadcast"]="message"
        await bot.confirm_admin(u,c);c.bot.send_message.assert_not_called()
        self.assertEqual(c.user_data["pending_broadcast"],"message")
    async def test_meeting(self):
        c=context();packet=create_invite(1,2,bot.TOKEN);u=query_update(2,"a:"+packet)
        await bot.meet_response(u,c)
        calls=c.bot.send_message.call_args_list
        self.assertEqual(calls[0].kwargs["chat_id"],1)
        self.assertIn("https://t.me/two",calls[0].kwargs["text"])
        self.assertIn("@one и @two",calls[1].kwargs["text"])
        self.assertIn("https://t.me/one",u.callback_query.message.reply_text.call_args.args[0])
        before=len(calls);await bot.meet_response(u,c);self.assertEqual(len(c.bot.send_message.call_args_list),before)
    async def test_banned_cannot_exchange(self):
        bot.can_exchange=AsyncMock(return_value=False)
        c=context();u=query_update(2,"a:"+create_invite(1,2,bot.TOKEN))
        await bot.meet_response(u,c)
        c.bot.send_message.assert_not_called()
    async def test_report_admin_guard_and_confirm(self):
        c=context();rid="00000000-0000-4000-8000-000000000001"
        u=query_update(2,"rep:banned_permanent:"+rid)
        await bot.moderate_report(u,c);u.callback_query.answer.assert_awaited()
        c.bot.send_message.assert_not_called()
        u=query_update(bot.ADMIN_ID,"rep:banned_permanent:"+rid)
        await bot.moderate_report(u,c)
        self.assertIn("Подтвердить",u.callback_query.message.reply_text.call_args.args[0])
        c.bot.send_message.assert_not_called()
    async def test_other_recipient(self):
        c=context();u=query_update(3,"a:"+create_invite(1,2,bot.TOKEN))
        await bot.meet_response(u,c);c.bot.send_message.assert_not_called()
    async def test_stats_and_audience(self):
        original=bot.profile_stats
        bot.profile_stats=AsyncMock(return_value=(282,281,1,1))
        try:
            c=context();u=query_update(bot.ADMIN_ID,"admin_count")
            await bot.admin_action(u,c)
            text=u.callback_query.message.reply_text.call_args.args[0]
            self.assertIn("Создано анкет: 282+",text)
            self.assertIn("Всего в базе: 281",text)
            self.assertIn("Сейчас онлайн: 1",text)
            u=query_update(bot.ADMIN_ID,"admin_broadcast_active");await bot.admin_action(u,c)
            self.assertTrue(c.user_data["broadcast_active"])
            u=update(bot.ADMIN_ID,"Привет");await bot.admin_text(u,c)
            self.assertTrue(c.user_data["broadcast_active"])
            self.assertIn("действующим анкетам",u.message.reply_text.call_args.args[0])
        finally:bot.profile_stats=original
    async def test_direct(self):
        c=context();u=update(bot.ADMIN_ID,"2::Привет!")
        c.user_data["mode"]="direct";await bot.admin_text(u,c)
        self.assertEqual(c.bot.send_message.call_args.kwargs,{"chat_id":2,"text":"Привет!"})

if __name__=="__main__":unittest.main(verbosity=2)
