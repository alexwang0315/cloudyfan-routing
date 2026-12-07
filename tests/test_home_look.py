"""The family page's looks (ADR 0047): every colour that carries words reads at 4.5:1 or better on what it sits
on, in light and in dark, for the plain look and for every theme (older eyes come first), and the themes the
script knows are the ones the styles colour."""
import re

import pytest

from cloudyfami_portal.http_link import HOME

PAGE = HOME.read_text(encoding='utf-8')
CSS = re.search(r'<style>(.*?)</style>', PAGE, re.S).group(1)
DARK_BLOCKS = re.compile(r'@media \(prefers-color-scheme: dark\) \{(.*?)\n\}', re.S)
LIGHT_CSS, DARK_CSS = DARK_BLOCKS.sub('', CSS), '\n'.join(DARK_BLOCKS.findall(CSS))
# Words (first) on a ground (second), as the page uses them.
PAIRS = [(ink, ground) for ink in ('ink', 'muted', 'accent', 'ok', 'warn', 'bad') for ground in ('bg', 'card', 'mine')] \
    + [('accent-ink', 'accent'), ('tone-ink', 'bad'), ('tone-ink', 'warn'), ('tone-ink', 'ok'), ('head-ink', 'head')]


def variables(css, selector):
    """The custom properties every `selector { ... }` block in `css` sets, later blocks winning."""
    found = {}
    for block in re.findall(re.escape(selector) + r'\s*\{([^}]*)\}', css):
        found.update(re.findall(r'--([a-z-]+):\s*(#[0-9a-fA-F]{6})\b', block))
    return found


def themes():
    return sorted(set(re.findall(r':root\[data-theme=([a-z-]+)\]\s*\{', CSS)))


def looks():
    """(name, colours) for each look in each mode, cascaded the way the browser does: a theme's light block
    outranks the plain dark block, and its own dark block comes after it."""
    plain_light, plain_dark = variables(LIGHT_CSS, ':root'), variables(DARK_CSS, ':root')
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
    low = {f'{ink} on {ground}': round(contrast(colours[ink], colours[ground]), 2) for ink, ground in PAIRS
           if ink in colours and ground in colours and contrast(colours[ink], colours[ground]) < 4.5}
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
