"""The family page's colours: every colour that carries words reads at 4.5:1 or better on what it sits on,
in light and in dark, for the plain look and for every theme (ADR 0047: older eyes come first)."""
import re

import pytest

from cloudyfami_portal.http_link import HOME

CSS = re.search(r'<style>(.*?)</style>', HOME.read_text(encoding='utf-8'), re.S).group(1)
DARK = re.search(r'@media \(prefers-color-scheme: dark\) \{(.*?)\n\}', CSS, re.S)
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
    light_css = CSS.replace(DARK.group(0), '')
    plain_light, plain_dark = variables(light_css, ':root'), variables(DARK.group(1), ':root')
    yield 'plain light', plain_light
    yield 'plain dark', {**plain_light, **plain_dark}
    for theme in themes():
        selector = f':root[data-theme={theme}]'
        light = variables(light_css, selector)
        yield f'{theme} light', {**plain_light, **light}
        yield f'{theme} dark', {**plain_light, **plain_dark, **light, **variables(DARK.group(1), selector)}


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
