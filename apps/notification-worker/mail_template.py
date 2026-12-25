"""Render the same validated Japanese notice for HTML and plain-text readers."""
import base64
from datetime import datetime
from html import escape
from pathlib import Path
import re

import delivery
import portal_links


CID = "notification-symbol"
TABLE = 'role="presentation" cellspacing="0" cellpadding="0" border="0"'
CELL = "border-bottom:1px solid #dce3ec;padding:10px 6px;text-align:left;vertical-align:top;"
HEADING = "font-size:18px;line-height:27px;margin:24px 0 8px;color:#162c47;"
FOOTER = "監視通知の受信者として登録されている方に自動配信しています。このメールには返信できません。"


def _logo():
    # Reuse the PNG in the approved Portal icon. Outlook does not need SVG or an external download.
    source = Path(__file__).with_name("favicon.svg")
    if not source.is_file():
        source = source.parents[1] / "portal/public/brand/favicon.svg"
    data = re.search(r'href="data:image/png;base64,([A-Za-z0-9+/=]+)"', source.read_text(encoding="utf-8"))
    if not data or not base64.b64decode(data[1], validate=True).startswith(b"\x89PNG\r\n\x1a\n"):
        raise ValueError("Expected a PNG notification logo")
    return dict(name="symbol.png", contentType="image/png", contentId=CID, contentInBase64=data[1])


def _name(value, maximum):
    if not isinstance(value, str) or len(value) > maximum or not re.fullmatch(r"[a-z][a-z0-9]*(?:-[a-z0-9]+)*", value):
        raise ValueError("Invalid notification name")
    return value


class Template:
    def __init__(self, env):
        self.product = _name(env["NOTIFICATION_PRODUCT_NAME"], 12)
        self.environment = _name(env["NOTIFICATION_ENVIRONMENT_NAME"], 4)
        self.targets = portal_links.resources(env["NOTIFICATION_PORTAL_RESOURCES"])
        self.logo = _logo()

    def content(self, message):
        mail = delivery.render(message, self.environment)
        destinations = portal_links.links(self.targets, message)
        local = datetime.fromtimestamp(message["at"], delivery.JST)
        daily = message["kind"] == "daily"
        title = ("証明書日報　" if daily else "") + mail["title"]
        label = mail["label"].removeprefix("証明書日報・")
        summary = [("製品名", self.product), ("環境名", self.environment),
                   ("確認時刻", f"{local:%Y/%m/%d %H:%M}（日本時間）")]
        if message["elapsed"] is not None:
            summary.append(("検知から", f"{message['elapsed']} 分"))
        if message["repeat"] and message["level"] != message["repeat"]:
            summary.append(("現在の重大度", message["level"]))

        lines = [f"{self.product} ({self.environment})　監視通知", f"【{label}】{title}", "", "サマリ",
                 *(key + "　" + value for key, value in summary), "", "詳細", mail["detail"]]
        if daily:
            lines.extend(f"{name}　{remaining}　有効期限 {expires}（日本時間）　{state}"
                         for name, remaining, expires, state in mail["rows"])
            lines.extend(mail["notes"])
        if mail["action"]:
            lines.extend(["", "確認事項", mail["action"]])
        lines.extend(["", "Azure ポータル", *(f"{name}\n{url}" for name, url in destinations),
                      "", self.product, FOOTER])
        return {"subject": mail["subject"] + "｜" + self.product, "plainText": "\n".join(lines),
                "html": _html(self.product, self.environment, daily, label, summary, mail, destinations)}


def _certificates(rows):
    if not rows:
        return ""

    def name_cell(name):
        if name.startswith("Firewall"):
            return 'Firewall<span style="display:inline-block">' + escape(name.removeprefix("Firewall")) + '</span>'
        return escape(name)

    headers = "".join(f'<th scope="col" style="{CELL}color:#405670;">{title}</th>'
                      for title in ("証明書", "残日数・有効期限（日本時間）", "状態"))
    body = "".join(
        f'<tr><th scope="row" width="25%" style="{CELL}">{name_cell(name)}</th>'
        f'<td width="40%" style="{CELL}"><strong>{escape(remaining)}</strong><br>'
        f'<span style="color:#405670;font-size:13px">{escape(expires)}</span></td>'
        f'<td style="{CELL}">{escape(state)}</td></tr>'
        for name, remaining, expires, state in rows)
    return (f'<table width="100%" cellspacing="0" cellpadding="0" style="border-collapse:collapse;font-size:14px;'
            f'line-height:22px"><thead><tr bgcolor="#f0f5fa">{headers}</tr></thead><tbody>{body}</tbody></table>')


def _button(name, url, primary):
    bg, fg = ("#0066b5", "#ffffff") if primary else ("#ffffff", "#005b9e")
    return (f'<table {TABLE} style="display:inline-table;margin:0 8px 8px 0"><tr>'
            f'<td bgcolor="{bg}" style="border:1px solid #0066b5;border-radius:4px;mso-padding-alt:11px 16px">'
            f'<a href="{escape(url)}" style="display:inline-block;padding:11px 16px;color:{fg};'
            f'font-size:14px;line-height:20px;font-weight:bold;text-decoration:none">'
            f'{escape(name)}を開く</a></td></tr></table>')


def _html(product, environment, daily, label, summary, mail, destinations):
    title = escape(mail["title"])
    heading = f'証明書日報　<span style="display:inline-block">{title}</span>' if daily else title
    status = label.removeprefix("継続・")
    if status in ("正常", "復旧"):
        fg, bg = "#09674c", "#e4f6ee"
    elif status in ("緊急", "重大", "要確認"):
        fg, bg = "#a3242b", "#fdeced"
    elif status in ("警告", "確認不能"):
        fg, bg = "#844400", "#fff2d4"
    else:
        fg, bg = "#005893", "#e6f3ff"
    fields = "".join(f'<tr><th scope="row" width="32%" style="{CELL}color:#405670">{escape(key)}</th>'
                     f'<td style="{CELL}">{escape(value)}</td></tr>' for key, value in summary)
    notes = "".join(f'<p style="margin:12px 0">{escape(line)}</p>' for line in mail["notes"])
    action = (f'<h2 style="{HEADING}">確認事項</h2><p style="margin:0">{escape(mail["action"])}</p>'
              if mail["action"] else "")
    buttons = "".join(_button(name, url, i == 0) for i, (name, url) in enumerate(destinations))
    return f"""<!doctype html>
<html lang="ja"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>{title}</title></head>
<body style="margin:0;background-color:#f1f5f9;color:#172b41;font-family:'Segoe UI','Yu Gothic UI',Meiryo,sans-serif">
<table {TABLE} bgcolor="#f1f5f9" width="100%"><tr><td align="center" style="padding:16px 0">
<!--[if mso]><table {TABLE} width="640"><tr><td><![endif]-->
<table {TABLE} width="100%" bgcolor="#ffffff" style="max-width:640px;border-top:4px solid #0066b5">
<tr><td style="padding:18px 5%;border-bottom:1px solid #dce3ec">
<table {TABLE} width="100%"><tr>
<td width="50"><img src="cid:{CID}" width="38" height="38" alt="" style="display:block;border:0"></td>
<td style="font-size:20px;font-weight:bold;color:#142f50">{escape(product)}</td>
<td align="right" style="font-size:14px;color:#405670">監視通知　<strong>{escape(environment)}</strong></td>
</tr></table></td></tr>
<tr><td style="padding:24px 5% 20px;font-size:15px;line-height:25px">
<table {TABLE}><tr><td bgcolor="{bg}" style="color:{fg};padding:3px 11px;font-size:14px;font-weight:bold;line-height:22px">{escape(label)}</td></tr></table>
<h1 style="font-size:24px;line-height:35px;margin:10px 0 0;color:#132f50">{heading}</h1>
<h2 style="{HEADING}">サマリ</h2>
<table width="100%" cellspacing="0" cellpadding="0" style="border-collapse:collapse;border-top:2px solid #a8bacb;font-size:15px;line-height:22px">{fields}</table>
<h2 style="{HEADING}">詳細</h2><p style="margin:0 0 12px">{escape(mail["detail"])}</p>
{_certificates(mail['rows'])}{notes}{action}
<h2 style="{HEADING}">Azure ポータル</h2>{buttons}
<p style="font-size:12px;line-height:19px;color:#52657a;margin:2px 0">リンク先は portal.azure.com です。閲覧には対象のアクセス権が必要です。</p>
</td></tr><tr><td bgcolor="#e8eef5" style="padding:16px 5%;font-size:13px;line-height:21px;color:#405670">
<strong>{escape(product)} ({escape(environment)})　監視通知</strong><br>{FOOTER}
</td></tr></table><!--[if mso]></td></tr></table><![endif]-->
</td></tr></table></body></html>"""
