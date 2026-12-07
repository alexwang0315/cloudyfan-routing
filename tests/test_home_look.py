"""The family page's looks (ADR 0047): every colour that carries words reads at 4.5:1 or better on what it sits
on, in light and in dark, for the plain look and for every theme (older eyes come first), and the themes the
script knows are the ones the styles colour."""
import json
import re
import shutil
import subprocess

import pytest

from cloudyfami_portal.http_link import HOME

PAGE = HOME.read_text(encoding='utf-8')
CSS = re.search(r'<style>(.*?)</style>', PAGE, re.S).group(1)
DARK_BLOCKS = re.compile(r'@media \(prefers-color-scheme: dark\) \{(.*?)\n\}', re.S)
LIGHT_CSS, DARK_CSS = DARK_BLOCKS.sub('', CSS), '\n'.join(DARK_BLOCKS.findall(CSS))
# Words (first) on a ground (second), as the page uses them.
PAIRS = [(ink, ground) for ink in ('ink', 'muted', 'accent', 'ok', 'warn', 'bad') for ground in ('bg', 'card', 'mine')] \
    + [('accent-ink', 'accent'), ('tone-ink', 'bad'), ('tone-ink', 'warn'), ('tone-ink', 'ok')]
THEMED = [('head-ink', 'head')]   # a theme's header
NOT_COLOURS = {'mark'}


def variables(css, selector):
    """The custom properties every `selector { ... }` block in `css` sets, later blocks winning."""
    found = {}
    for block in re.findall(re.escape(selector) + r'\s*\{([^}]*)\}', css):
        for name, value in re.findall(r'--([a-z-]+):\s*([^;]+);', block):
            if name not in NOT_COLOURS:
                assert re.fullmatch(r'#[0-9a-fA-F]{6}', value.strip()), f'{selector} --{name}: {value} is not #rrggbb'
                found[name] = value.strip()
    return found


def themes():
    return sorted(set(re.findall(r':root\[data-theme=([a-z-]+)\]\s*\{', CSS)))


def looks():
    """(name, colours) for each look in each mode, cascaded the way the browser does: a theme's light block
    outranks the plain dark block, and its own dark block comes after it."""
    plain_light, plain_dark = variables(LIGHT_CSS, ':root'), variables(DARK_CSS, ':root')
    assert plain_light and plain_dark and set(plain_dark) <= set(plain_light)
    yield 'plain light', plain_light
    yield 'plain dark', {**plain_light, **plain_dark}
    for theme in themes():
        selector = f':root[data-theme={theme}]'
        light = variables(LIGHT_CSS, selector)
        yield f'{theme} light', {**plain_light, **light}
        yield f'{theme} dark', {**plain_light, **plain_dark, **light, **variables(DARK_CSS, selector)}


def luminance(colour):
    parts = [int(colour[i:i + 2], 16) / 255 for i in (1, 3, 5)]
    red, green, blue = [part / 12.92 if part <= 0.03928 else ((part + 0.055) / 1.055) ** 2.4 for part in parts]
    return 0.2126 * red + 0.7152 * green + 0.0722 * blue


def contrast(one, other):
    light, dark = sorted([luminance(one), luminance(other)], reverse=True)
    return (light + 0.05) / (dark + 0.05)


@pytest.mark.parametrize('name,colours', list(looks()), ids=[name for name, _ in looks()])
def test_words_read_on_their_ground(name, colours):
    pairs = PAIRS + (THEMED if not name.startswith('plain') else [])
    low = {f'{ink} on {ground}': round(contrast(colours[ink], colours[ground]), 2) for ink, ground in pairs
           if contrast(colours[ink], colours[ground]) < 4.5}   # a colour that is not set is a KeyError, not a pass
    assert not low, f'{name}: {low}'


def test_every_theme_the_script_knows_is_coloured_for_light_and_dark():
    known = re.search(r'^const THEMES = \{(.*)\};$', PAGE, re.M).group(1)
    named = sorted(re.findall(r"'([a-z-]+)': \{ name:", known))
    assert named and named == themes()
    for theme in named:
        selector = f':root[data-theme={theme}]'
        assert variables(LIGHT_CSS, selector) and variables(DARK_CSS, selector), theme
        assert {'head', 'head-ink'} <= set(variables(LIGHT_CSS, selector)), theme


def test_no_greeting_says_the_home_is_safe():
    known = re.search(r'^const THEMES = \{(.*)\};$', PAGE, re.M).group(1)
    for word in ('平安', '安全', '沒事', '放心'):
        assert word not in known


# What the page makes of settings, run as the page runs it: the part of its script that reads them is plain
# functions, taken out of the page and given settings to read.
READER = re.search(r'^const CATALOG = 1;$.*?^function readLook\(settings\) \{.*?^\}$', PAGE, re.M | re.S)


def read_look(*settings):
    script = READER.group(0) + '\nconsole.log(JSON.stringify(JSON.parse(process.argv[1]).map(readLook)));'
    done = subprocess.run(['node', '-e', script, json.dumps(settings)], capture_output=True, text=True, timeout=30)
    assert done.returncode == 0, done.stderr
    return json.loads(done.stdout)


needs_node = pytest.mark.skipif(shutil.which('node') is None, reason='node runs the page\'s own reader')
ALL_TABS = ['ask', 'messages', 'family', 'device']


@needs_node
def test_settings_are_read_as_listed_values_only():
    plain, simple, new_year, odd = read_look(
        {},
        {'tabs': ['messages'], 'text_size': 'large', 'examples': ['瓦斯行電話幾號？']},
        {'theme': {'id': 'lunar-new-year', 'day': 1801843200, 'until': 1803139200}},
        {'tabs': ['ask', 'calendar'], 'theme': {'id': 'constructor'}, 'text_size': '__proto__', 'later': 1})
    assert plain == {'tabs': ALL_TABS, 'theme': None, 'size': 'normal', 'quick': [], 'examples': [], 'ignored': []}
    assert simple['tabs'] == ['ask', 'messages'] and simple['size'] == 'large' and simple['ignored'] == []
    assert simple['examples'] == ['瓦斯行電話幾號？']
    assert new_year['theme'] == {'id': 'lunar-new-year', 'day': 1801843200, 'until': 1803139200}
    # A field with a value the page does not list stays plain as a whole, and HCA is told which.
    assert odd == {**plain, 'ignored': ['tabs', 'theme', 'text_size', 'later']}


@needs_node
def test_settings_that_are_not_settings_leave_the_plain_look():
    plain = read_look({})[0]
    for broken in ('全部換掉', 7, None, [], [{'tabs': ['ask']}],
                   {'tabs': 'ask', 'theme': 'lunar-new-year', 'quick': {'label': 'x'}, 'examples': '一句'}):
        look = read_look(broken)[0]
        assert {**look, 'ignored': []} == plain, broken


@needs_node
def test_a_theme_with_a_time_the_page_cannot_read_stays_off():
    for theme in ({'id': 'lunar-new-year', 'until': 1803139200000}, {'id': 'lunar-new-year', 'day': 'soon'},
                  {'id': 'lunar-new-year', 'until': None}, {'id': 'lunar-new-year', 'until': -5}):
        look = read_look({'theme': theme})[0]
        assert look['theme'] is None and look['ignored'] == ['theme'], theme
    assert read_look({'theme': {'id': 'default'}})[0]['ignored'] == []
    assert read_look({'theme': {'id': 'lunar-new-year'}})[0]['theme'] == {'id': 'lunar-new-year', 'day': 0, 'until': 0}


@needs_node
def test_the_words_of_buttons_and_examples_are_plain_short_and_visible():
    quick = [{'label': '<img src=x onerror=alert(1)>', 'ask': 'A' * 500}, {'label': '瓦斯行電話'},
             {'label': '瓦斯行電話\u200b', 'ask': '別的話'}, {'label': '\u200b\u2060\u3164'}, {'label': '換行\n與\u202e反向'},
             'text', None, {'label': ''}, {'ask': '沒有字'}] + [{'label': f'第{n}顆'} for n in range(9)]
    look = read_look({'quick': quick, 'examples': ['<b>粗體</b>', 5, '很長' * 40, '\u200d', '第三句', '第四句']})[0]
    assert look['quick'] == [{'label': '<img src=x o', 'ask': 'A' * 100}, {'label': '瓦斯行電話', 'ask': '瓦斯行電話'},
                             {'label': '換行 與反向', 'ask': '換行 與反向'}, {'label': '第0顆', 'ask': '第0顆'},
                             {'label': '第1顆', 'ask': '第1顆'}, {'label': '第2顆', 'ask': '第2顆'}]
    assert look['examples'] == ['<b>粗體</b>', '很長' * 15, '第三句']
    assert look['ignored'] == []
