"""The alert image card: the dark navy card with the green glow (red for PUT), the circular WS falcon logo and the
footer from call 7, carrying only the contract data of Bader's image 16 (call 9): the symbol and strike, the
expiry date with a CALL or PUT badge, and the entry price. The targets, the stop and the rest go in the text
under the card. Drawn at twice the 662 x 371 reference size. English only (Bader, call 8).

The daily and weekly result reports (Bader, Oct 11) are drawn here too, in the same colours and with the same
logo: one image with every trade of the day, and one image with a row per day of the week, each with the totals
at the bottom. Their labels are in English and Arabic, as in the samples he sent."""

import io
import logging
import os

import arabic_reshaper
import numpy as np
from bidi.algorithm import get_display
from PIL import Image, ImageDraw, ImageFont

from settings import resolve_path

logger = logging.getLogger("card")

NAVY = (14, 22, 41)
GREEN = (39, 226, 75)
RED = (255, 72, 72)
WHITE = (255, 255, 255)
FOOT_GREY = (116, 124, 133)
LIGHT_GREY = (176, 184, 194)
AMBER = (255, 190, 60)
LINE = (38, 48, 70)
STATUS_COLOR = {"WIN": GREEN, "LOSS": RED, "OPEN": AMBER}


class CardRenderer:
    def __init__(self, cfg, labels):
        self.w = cfg.int("card", "width")
        self.h = cfg.int("card", "height")
        self.scale = self.w / 662.0
        self.footer = cfg.str("card", "footer_text")
        self.latin_path = resolve_path(cfg.str("card", "font_latin"))
        self.arabic_path = resolve_path(cfg.str("card", "font_arabic"))
        self.labels = labels["card"]
        self.report = labels["report"]
        logo_file = resolve_path(cfg.str("card", "logo_file"))
        size = cfg.int("card", "logo_size")
        if not os.path.exists(logo_file):
            source = resolve_path(cfg.str("card", "logo_source"))
            with Image.open(source) as big:
                small = big.convert("RGBA").resize((size, size), Image.LANCZOS)
                small.save(logo_file)
            logger.info("Logo resized from %s to %s (%d px)", source, logo_file, size)
        self.logo = Image.open(logo_file).convert("RGBA").resize((size, size), Image.LANCZOS)
        self._fonts = {}
        self._backgrounds = {}

    def _font(self, px, weight, arabic=False):
        key = (px, weight, arabic)
        if key in self._fonts:
            return self._fonts[key]
        # basic layout on every machine: Arabic is shaped and reordered before drawing (_put), and the raqm layout
        # (present on the Linux server, not on Windows) would reorder it a second time and print it backwards
        font = ImageFont.truetype(self.arabic_path if arabic else self.latin_path, int(px),
                                  layout_engine=ImageFont.Layout.BASIC)
        try:
            axes = font.get_variation_axes()
            values = []
            for axis in axes:
                name = axis.get("name", b"")
                name = name.decode() if isinstance(name, bytes) else str(name)
                if name.lower().startswith("weight") or name.lower() == "wght":
                    values.append(weight)
                elif name.lower().startswith("optical") or name.lower() == "opsz":
                    values.append(max(axis["minimum"], min(axis["maximum"], int(px / self.scale))))
                else:
                    values.append(axis.get("default", axis["minimum"]))
            font.set_variation_by_axes(values)
        except (OSError, AttributeError, KeyError):
            pass
        self._fonts[key] = font
        return font

    def _background(self, color):
        if color in self._backgrounds:
            return self._backgrounds[color].copy()
        yy, xx = np.mgrid[0:self.h, 0:self.w].astype(np.float32)
        cx, cy = 630 * self.scale, 40 * self.scale
        rx, ry = 360 * self.scale, 320 * self.scale
        dist = np.sqrt(((xx - cx) / rx) ** 2 + ((yy - cy) / ry) ** 2)
        glow = np.clip(1.0 - dist, 0.0, 1.0) ** 1.6
        base = np.array(NAVY, dtype=np.float32)
        tint = np.array(color, dtype=np.float32)
        img = base[None, None, :] * (1.0 - glow[..., None]) + tint[None, None, :] * glow[..., None]
        image = Image.fromarray(img.astype(np.uint8))
        self._backgrounds[color] = image
        return image.copy()

    def render(self, direction, title, expiry_text, price_text):
        s = self.scale
        accent = GREEN if direction == "CALL" else RED
        glow_color = (0, 131, 29) if direction == "CALL" else (150, 16, 24)
        img = self._background(glow_color)
        draw = ImageDraw.Draw(img)
        draw.rectangle([0, 0, int(7 * s), self.h], fill=accent)
        x0 = 29 * s
        # symbol and strike, shrunk if a long name would reach the logo
        size = 52
        big = self._font(size * s, 800)
        while size > 34 and draw.textlength(title, font=big) > 320 * s:
            size -= 2
            big = self._font(size * s, 800)
        draw.text((x0, 40 * s), title, font=big, fill=WHITE)
        tx = x0 + draw.textlength(title, font=big) + 14 * s
        top, bottom = 48 * s, 48 * s + size * 0.62 * s
        if direction == "CALL":
            draw.polygon([(tx, bottom), (tx + 32 * s, bottom), (tx + 16 * s, top)], fill=accent)
        else:
            draw.polygon([(tx, top), (tx + 32 * s, top), (tx + 16 * s, bottom)], fill=accent)
        # expiry date and the CALL or PUT badge
        date_font = self._font(22 * s, 500)
        y2 = 112 * s
        draw.text((x0, y2), expiry_text, font=date_font, fill=LIGHT_GREY)
        badge_font = self._font(19 * s, 800)
        word = "CALL" if direction == "CALL" else "PUT"
        bx = x0 + draw.textlength(expiry_text, font=date_font) + 18 * s
        bw = draw.textlength(word, font=badge_font) + 24 * s
        draw.rounded_rectangle([bx, y2 - 3 * s, bx + bw, y2 + 29 * s], radius=int(7 * s), outline=accent,
                               width=max(2, int(2 * s)))
        draw.text((bx + 12 * s, y2 + 1 * s), word, font=badge_font, fill=accent)
        # entry price, then its label under it as in image 16
        price_font = self._font(76 * s, 800)
        draw.text((x0 - 2 * s, 158 * s), price_text, font=price_font, fill=WHITE)
        label_font = self._font(19 * s, 500)
        draw.text((x0, 258 * s), self.labels["entry_en"], font=label_font, fill=LIGHT_GREY)
        img.paste(self.logo, (int(394 * s), int(51 * s)), self.logo)
        foot = self._font(17 * s, 400)
        foot_w = draw.textlength(self.footer, font=foot)
        draw.text((self.w - 34 * s - foot_w, 329 * s), self.footer, font=foot, fill=FOOT_GREY)
        buffer = io.BytesIO()
        img.save(buffer, format="PNG", optimize=True)
        return buffer.getvalue()

    # ------------------------------------------------------------------------------------------ result reports
    def _put(self, draw, xy, text, px, weight, fill, anchor="la", arabic=False):
        """Draws one piece of text and returns its width. Arabic is shaped and reordered first, because the
        basic text layout draws the letters as given."""
        if arabic:
            text = get_display(arabic_reshaper.reshape(text))
        font = self._font(px, weight, arabic)
        draw.text(xy, text, font=font, fill=fill, anchor=anchor)
        return draw.textlength(text, font=font)

    def _mark(self, draw, x, y, size, status):
        """A small tick (win), cross (loss) or ring (open) with its top left corner at x, y."""
        color = STATUS_COLOR[status]
        width = max(2, int(size / 5))
        if status == "WIN":
            draw.line([(x, y + size * 0.55), (x + size * 0.38, y + size * 0.92), (x + size, y + size * 0.1)],
                      fill=color, width=width, joint="curve")
        elif status == "LOSS":
            draw.line([(x, y), (x + size, y + size)], fill=color, width=width)
            draw.line([(x, y + size), (x + size, y)], fill=color, width=width)
        else:
            draw.ellipse([x, y, x + size, y + size], outline=color, width=width)

    def _totals(self, draw, x0, y, width, s, totals):
        """The five totals under a report: trades, win rate, won, lost and net."""
        lab = self.report
        net_color = GREEN if totals["net_value"] > 0 else RED if totals["net_value"] < 0 else WHITE
        cells = [("trades", totals["trades"], WHITE), ("win_rate", totals["win_rate"], WHITE),
                 ("won", totals["won"], GREEN), ("lost", totals["lost"], RED), ("net", totals["net"], net_color)]
        step = width / float(len(cells))
        for i, (key, value, color) in enumerate(cells):
            x = x0 + i * step
            self._put(draw, (x, y), lab[key + "_en"], 9 * s, 700, LIGHT_GREY)
            self._put(draw, (x, y + 12 * s), lab[key + "_ar"], 9 * s, 500, FOOT_GREY, arabic=True)
            size = 20
            while size > 12 and draw.textlength(value, font=self._font(size * s, 800)) > step - 8 * s:
                size -= 1
            self._put(draw, (x, y + 30 * s), value, size * s, 800, color)

    def _png(self, img):
        buffer = io.BytesIO()
        img.save(buffer, format="PNG", optimize=True)
        return buffer.getvalue()

    def render_daily_report(self, width, date_text, rows, totals):
        """rows: title, prices, pnl and status (WIN, LOSS or OPEN) per trade; totals: the texts for the bottom line
        plus net_value for its colour."""
        lab = self.report
        s = width / 662.0
        margin, gap, row_h = 22 * s, 18 * s, 32 * s
        count = len(rows)
        cols = 1 if count <= 5 else 2 if count <= 14 else 3
        lines = max(1, -(-count // cols))
        top = 104 * s
        height = int(top + lines * row_h + 12 * s + 74 * s)
        img = Image.new("RGB", (int(width), height), NAVY)
        draw = ImageDraw.Draw(img)
        self._put(draw, (margin, 18 * s), date_text, 15 * s, 700, LIGHT_GREY)
        self._put(draw, (margin, 40 * s), lab["daily_title_en"], 24 * s, 800, WHITE)
        self._put(draw, (margin, 72 * s), lab["daily_title_ar"], 13 * s, 500, LIGHT_GREY, arabic=True)
        logo = self.logo.resize((int(70 * s), int(70 * s)), Image.LANCZOS)
        img.paste(logo, (int(width - margin - 70 * s), int(14 * s)), logo)
        draw.line([(margin, top - 6 * s), (width - margin, top - 6 * s)], fill=LINE, width=max(1, int(s)))
        col_w = (width - 2 * margin - (cols - 1) * gap) / float(cols)
        if not rows:
            self._put(draw, (width / 2.0, top + 4 * s), lab["no_trades_en"], 13 * s, 600, LIGHT_GREY, anchor="ma")
        for i, row in enumerate(rows):
            x = margin + (i // lines) * (col_w + gap)
            y = top + (i % lines) * row_h
            right = x + col_w
            color = STATUS_COLOR[row["status"]]
            self._put(draw, (x, y), row["title"], 13 * s, 800, WHITE)
            self._put(draw, (x, y + 16 * s), row["prices"], 10 * s, 500, LIGHT_GREY)
            self._put(draw, (right, y), row["pnl"], 13 * s, 800, color, anchor="ra")
            key = row["status"].lower()
            word_w = self._put(draw, (right, y + 17 * s), lab[key + "_en"], 8 * s, 800, color, anchor="ra")
            self._mark(draw, right - word_w - 11 * s, y + 18 * s, 7 * s, row["status"])
            self._put(draw, (right - word_w - 16 * s, y + 15 * s), lab[key + "_ar"], 9 * s, 500, FOOT_GREY,
                      anchor="ra", arabic=True)
            draw.line([(x, y + row_h - 3 * s), (right, y + row_h - 3 * s)], fill=LINE, width=1)
        base = top + lines * row_h + 6 * s
        draw.line([(margin, base), (width - margin, base)], fill=LINE, width=max(1, int(s)))
        self._totals(draw, margin, base + 10 * s, width - 2 * margin, s, totals)
        return self._png(img)

    def render_weekly_report(self, width, range_text, days, totals):
        """days: name_en, name_ar, sub (date and number of trades), net, net_value and stats per session day."""
        lab = self.report
        s = width / 512.0
        margin, row_h = 30 * s, 64 * s
        top = 208 * s
        height = int(top + len(days) * row_h + 14 * s + 78 * s)
        img = Image.new("RGB", (int(width), height), NAVY)
        draw = ImageDraw.Draw(img)
        logo = self.logo.resize((int(72 * s), int(72 * s)), Image.LANCZOS)
        img.paste(logo, (int(margin), int(26 * s)), logo)
        self._put(draw, (width - margin, 54 * s), range_text, 16 * s, 600, LIGHT_GREY, anchor="ra")
        self._put(draw, (margin, 118 * s), lab["weekly_title_en"], 30 * s, 800, WHITE)
        self._put(draw, (margin, 158 * s), lab["weekly_title_ar"], 18 * s, 500, LIGHT_GREY, arabic=True)
        draw.line([(margin, top - 10 * s), (width - margin, top - 10 * s)], fill=LINE, width=max(1, int(s)))
        for i, day in enumerate(days):
            y = top + i * row_h
            name_w = self._put(draw, (margin, y), day["name_en"], 24 * s, 700, WHITE)
            self._put(draw, (margin + name_w + 10 * s, y + 6 * s), day["name_ar"], 15 * s, 500, LIGHT_GREY,
                      arabic=True)
            self._put(draw, (margin, y + 32 * s), day["sub"], 12 * s, 500, LIGHT_GREY)
            color = GREEN if day["net_value"] > 0 else RED if day["net_value"] < 0 else LIGHT_GREY
            self._put(draw, (width - margin, y), day["net"], 24 * s, 800, color, anchor="ra")
            self._put(draw, (width - margin, y + 32 * s), day["stats"], 12 * s, 500, LIGHT_GREY, anchor="ra")
            draw.line([(margin, y + row_h - 8 * s), (width - margin, y + row_h - 8 * s)], fill=LINE, width=1)
        base = top + len(days) * row_h
        self._totals(draw, margin, base + 8 * s, width - 2 * margin, s, totals)
        return self._png(img)
