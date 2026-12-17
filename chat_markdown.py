from html import escape

from markdown_it import MarkdownIt
from markupsafe import Markup
from pygments import highlight
from pygments.formatters import HtmlFormatter
from pygments.lexers import get_lexer_by_name
from pygments.util import ClassNotFound


def render_fence(tokens, index, options, env):
    token = tokens[index]
    language = (token.info.split() or [""])[0]
    code = escape(token.content)
    if language:
        try:
            lexer = get_lexer_by_name(language, stripnl=False, ensurenl=False)
        except ClassNotFound:
            pass
        else:
            code = highlight(token.content, lexer, HtmlFormatter(nowrap=True))
    return (f'<div class="code-block"><div class="code-toolbar"><span>{escape(language) or "코드"}</span>'
            '<button type="button" data-copy-code aria-label="코드 복사">복사</button></div>'
            f'<pre><code>{code}</code></pre></div>')


parser = MarkdownIt("commonmark", {"html": False}).enable(["table", "strikethrough"])
parser.renderer.rules["fence"] = render_fence


def render_markdown(body):
    return Markup(parser.render(body))
