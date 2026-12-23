"""The page the client sees in the Home Assistant side bar."""
import html
import time

T = {
    "pt": {
        "title": "NC Inovar", "none": "Não há pedidos da NC Inovar.", "none2": "Quando precisarmos de ver o seu ecrã ou de trabalhar fora do horário combinado, o pedido aparece aqui.",
        "screen": "A NC Inovar pede acesso ao seu ecrã", "early": "A NC Inovar pede para actualizar agora", "session": "A NC Inovar pede para trabalhar agora", "test": "Pedido de teste da NC Inovar",
        "min": "Durante {} minutos.", "end_any": "Pode terminar quando quiser.", "pause": "As automações podem parar durante alguns minutos.", "yes": "Aceitar", "no": "Recusar",
        "open": "A NC Inovar está a ver o seu ecrã", "until": "Termina às {}.", "stop": "Terminar já", "mcp": "A NC Inovar está a trabalhar nas automações", "link_ok": "Ligado à NC Inovar", "link_no": "Sem ligação à NC Inovar",
        "code": "Falta o código de ligação. Abra a configuração desta aplicação.", "testq": "Toque em Aceitar para confirmar que recebe os nossos pedidos."},
    "en": {
        "title": "NC Inovar", "none": "There are no requests from NC Inovar.", "none2": "When we need to see your screen or work outside the agreed hours, the request appears here.",
        "screen": "NC Inovar asks to access your screen", "early": "NC Inovar asks to update now", "session": "NC Inovar asks to work now", "test": "Test request from NC Inovar",
        "min": "For {} minutes.", "end_any": "You can end it at any time.", "pause": "Automations may pause for a few minutes.", "yes": "Accept", "no": "Decline",
        "open": "NC Inovar is viewing your screen", "until": "Ends at {}.", "stop": "End now", "mcp": "NC Inovar is working on your automations", "link_ok": "Connected to NC Inovar", "link_no": "Not connected to NC Inovar",
        "code": "The connection code is missing. Open this app's configuration.", "testq": "Tap Accept to confirm you receive our requests."},
}
CSS = """:root{color-scheme:light dark;--bg:#f2f5f8;--card:#fff;--ink:#0a1628;--mut:#55657a;--line:#dae2ea}
@media(prefers-color-scheme:dark){:root{--bg:#081120;--card:#0f1c2f;--ink:#e9eff6;--mut:#97a8bc;--line:#24364e}}
*{box-sizing:border-box}body{margin:0;background:var(--bg);color:var(--ink);font:16px/1.5 system-ui,sans-serif;padding:24px 16px}
main{max-width:520px;margin:0 auto}h1{font-size:20px;margin:0 0 16px}h2{font-size:19px;margin:0 0 8px;line-height:1.3}p{margin:0 0 10px}
.c{background:var(--card);border:1px solid var(--line);border-radius:14px;padding:20px;margin-bottom:14px;overflow-wrap:anywhere}.m{color:var(--mut);font-size:14px}
form{display:flex;gap:10px;margin-top:16px}button{flex:1;min-height:48px;border-radius:10px;border:1px solid var(--line);background:transparent;color:inherit;font:600 16px system-ui;cursor:pointer}
button.p{background:#14b5a2;border-color:#14b5a2;color:#06231f}button.d{border-color:#d2323a;color:#d2323a}button:focus-visible{outline:3px solid #14b5a2;outline-offset:2px}"""


def page(lang: str, csrf: str, pending: list[dict], screen: dict | None, mcp_end: float | None, linked: bool, paired: bool) -> str:
    t, e = T["pt" if lang.lower().startswith("pt") else "en"], html.escape
    clock = lambda s: time.strftime("%H:%M", time.localtime(s))
    out = []
    for q in pending:
        extra = {"screen": t["end_any"], "early": t["pause"], "session": t["pause"]}.get(q["kind"], "")
        body = f"<p>{t['testq']}</p>" if q["kind"] == "test" else f"<p>{e(q['why'])}</p><p class=m>{t['min'].format(q['minutes'])} {extra}</p>"
        out.append(f"<section class=c><h2>{t[q['kind']]}</h2>{body}<form method=post action=answer><input type=hidden name=csrf value='{csrf}'><input type=hidden name=id value='{e(q['id'])}'>"
                   f"<button name=answer value=no>{t['no']}</button><button class=p name=answer value=ok>{t['yes']}</button></form></section>")
    if screen:
        out.append(f"<section class=c><h2>{t['open']}</h2><p>{e(screen['why'])}</p><p class=m>{t['until'].format(clock(screen['end']))}</p><form method=post action=answer><input type=hidden name=csrf value='{csrf}'>"
                   f"<input type=hidden name=id value='{e(screen['id'])}'><button class=d name=answer value=end>{t['stop']}</button></form></section>")
    if mcp_end:
        out.append(f"<section class=c><h2>{t['mcp']}</h2><p class=m>{t['until'].format(clock(mcp_end))}</p></section>")
    if not out:
        out.append(f"<section class=c><h2>{t['none']}</h2><p class=m>{t['none2']}</p></section>")
    status = t["code"] if not paired else t["link_ok"] if linked else t["link_no"]
    return (f"<!DOCTYPE html><html lang={'pt' if t is T['pt'] else 'en'}><meta charset=utf-8><meta name=viewport content='width=device-width,initial-scale=1'><meta http-equiv=refresh content=15>"
            f"<title>{t['title']}</title><style>{CSS}</style><main><h1>{t['title']}</h1>{''.join(out)}<p class=m>{status}</p></main></html>")
