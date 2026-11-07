"""Применение исправления: стереть слово и напечатать его в другой раскладке.

Последовательность ровно такая, какую ждёт пользователь:
    1. Backspace на длину набранного слова (плюс разделитель, если он уже ушёл в приложение);
    2. переключение раскладки (если нужно) с паузой на обработку компоновщиком;
    3. печать правильного слова и разделителя;
    4. возврат раскладки в ту, в которой пользователь печатал.

Важно: разделитель уже доставлено приложению (мы реагируем на нажатие пробела),
поэтому его приходится стирать и печатать заново. Запрещены только Enter, Tab и
Escape — у них есть побочный эффект, который нечем отменить. Остальное
(цифры, «/», «(» и прочее) стирается и печатается заново безопасно.
"""

from __future__ import annotations

import logging
import time

from .buffer import UNSAFE_SEPARATORS
from .config import Config
from .detector import Decision
from .injector import Injector
from .keys import ModifierState
from .layout_state import LayoutState
from .xkb import LayoutTables

log = logging.getLogger(__name__)


class Fixer:
    """Исполнитель: превращает решение детектора в реальные нажатия."""

    def __init__(
        self,
        injector: Injector,
        tables: LayoutTables,
        state: LayoutState,
        config: Config,
        mods: ModifierState | None = None,
    ):
        self.injector = injector
        self.tables = tables
        self.state = state
        self.config = config
        # Состояние клавиатуры нужно в момент инъекции, а не в момент решения:
        # между нием пользователь успевает нажать Shift или включить Caps Lock.
        self.mods = mods
        self.fixes = 0
        self.fixes_skipped = 0

    def _separator_to_type(
        self, separator: str, source_layout: str, target_layout: str
    ) -> str | None:
        """Разделитель в том виде, в каком его можно напечатать в целевой раскладке.

        Символа «&» в русской раскладке вообще нет: на этой клавише в русской
        «?». Если вы нажали русский «?», а раскладка была английская, то после
        переключения печатать надо «?» — ровно как слово. Без этого правка
        отменяется и слова с вопросительным знаком не исправляются никогда.

        ``None`` — разделитель нечем напечатать ни так, ни иначе.
        """
        if not separator:
            return ""
        if self.tables.to_key(target_layout, separator) is not None:
            return separator
        converted = self.tables.convert(separator, source_layout, target_layout)
        if converted and self.tables.to_key(target_layout, converted) is not None:
            # Только если в целевой раскладке это тоже не буква. «[» в русской
            # раскладке даёт «Х», но пользователь нажал «[» как знак, и
            # подставлять ему букву нельзя. А «&» -> «?» — тот же знак на
            # другой клавише, вот это подставляем.
            if converted.isalpha():
                return None
            log.debug(
                "разделитель %r в %r не существует, печатаю %r",
                separator, target_layout, converted,
            )
            return converted
        return None

    def _type_replacement(
        self, converted: str, separator: str, target: str, switched: bool
    ) -> None:
        """Напечатать исправленное слово, не потеряв первый символ.

        Первая буква после смены раскладки — самое хрупкое место всей правки:
        группа в X уже новая, а приложение ещё применяет её к вводу, и
        композитор может выбросить первый пакет событий. На экране это
        выглядит как «обавляй» вместо «добавляй» — первая буква просто
        исчезает (жалоба 07.11, decisions.log 11:42:17).

        Поэтому после смены раскладки первый символ печатается дважды, а лишняя
        копия снимается Backspace'ом: копии встают подряд, так что удаление
        последней возвращает строку в нужный вид — и «добавляй», и «ддобавляй»
        превращаются в «добавляй».
        """
        text = converted + separator
        if not text:
            return
        emit_first_twice = switched and len(text) > 1 and converted
        if emit_first_twice:
            copies = self.injector.type_first_char(text, target)
            rest = text[1:]
        else:
            copies = 0
            rest = text
        skipped = self.injector.type_text(rest, target)
        if skipped:
            log.warning("не удалось напечатать символы: %s", skipped)
        if copies == 2:
            self.injector.backspace(1)
            log.debug("первый символ напечатан дважды, лишняя копия снята")

    def _modifier_problem(self) -> str | None:
        """Почему сейчас нельзя печатать: инъекция идёт в «чистую» клавиатуру.

        Решение принимается по ``word.lower()``, поэтому зажатый Shift или
        включённый Caps Lock молча испортят регистр: демон решил напечатать
        «привет», а на экране окажется «ПРИВЕТ». Ctrl/Alt/Super опаснее —
        ими Backspace и буквы превращаются в горячие клавиши.
        """
        if self.mods is None:
            return None
        if self.mods.caps:
            return "включён Caps Lock — инъекция изменит регистр"
        if self.mods.shift:
            return "зажат Shift — инъекция изменит регистр"
        if self.mods.command:
            return "зажат Ctrl/Alt/Super — инъекция станет горячей клавишей"
        return None

    def is_modifier_block(self, reason: str) -> bool:
        """Отказ вызван ЗАЖАТЫМ модификатором — его можно переждать.

        Caps Lock сюда не входит: его не отпускают, а переключают, так что ждать
        нечего. Остальные отказы (Enter, непечатаемый разделитель) переждать
        нельзя, их надо записывать как отмену сразу.
        """
        return "зажат" in reason

    def can_apply(self, decision: Decision, separator: str) -> tuple[bool, str]:
        """Можно ли применить исправление (безопасность важнее полноты)."""
        if not decision.fix or not decision.converted or not decision.target_layout:
            return False, "решение не требует исправления"
        problem = self._modifier_problem()
        if problem is not None:
            return False, problem
        if separator and separator in UNSAFE_SEPARATORS:
            return False, f"разделитель {separator!r} — Enter/Tab/Escape, эффект уже наступил"
        if len(separator) > 1:
            # apply() стирает ровно len(separator) символов Backspace'ом.
            return False, f"разделитель {separator!r} — не один символ, стереть его нечем"
        if decision.target_layout not in self.tables.layouts:
            return False, f"раскладка {decision.target_layout!r} недоступна"
        for char in decision.converted:
            if self.tables.to_key(decision.target_layout, char) is None:
                return False, f"символ {char!r} нельзя напечатать в {decision.target_layout!r}"
        if self._separator_to_type(separator, decision.layout, decision.target_layout) is None:
            return False, f"разделитель {separator!r} нельзя напечатать в {decision.target_layout!r}"
        return True, ""

    def apply(self, decision: Decision, separator: str) -> bool:
        """Стереть слово с разделителем и напечатать исправленный вариант."""
        allowed, why = self.can_apply(decision, separator)
        if not allowed:
            log.info("исправление отменено: %s", why)
            return False

        assert decision.converted and decision.target_layout  # проверено в can_apply
        separator = self._separator_to_type(
            separator, decision.layout, decision.target_layout
        )
        assert separator is not None
        # Раскладка, в которой пользователь печатал: возвращаем её только если
        # включено restore_layout, по умолчанию остаёмся в целевой.
        original = self.state.current
        target = decision.target_layout

        # СНАЧАЛА переключаемся, потом стираем. Раньше было наоборот, и при
        # неудачном переключении (в логе «не удалось переключиться на 'ru'»)
        # слово уже стиралось, а русский текст печатался в английской
        # раскладке. Для пользователя это выглядит как «клавиши не нажимаются»:
        # вместо правки на экране оказывается мусор.
        switched = self.state.ensure(target)
        if self.state.current != target:
            self.fixes_skipped += 1
            log.warning(
                "не удалось переключиться на %r (в %r) — текст не трогаю",
                target, self.state.current,
            )
            return False

        # Пауза после переключения ПЕРЕД печатью. Без неё первый напечатанный
        # символ уходит в старую раскладку: у пользователя на экране вместо
        # «включил» появлялось «dключил» — первая буква английская, остальные
        # русские. Группа в X уже новая (её и проверяет ensure), но приложение
        # применяет смену раскладки к вводу позже, и самый первый символ
        # успевает попасть в прежнюю.
        #
        # Раньше эту паузу делал toggle(), и я её убрал, потому что она
        # блокировала event loop. Теперь чтение клавиатуры живёт в отдельном
        # потоке: за время сна события ждут в очереди и не теряются.
        if switched and self.config.settle:
            # config.settle УЖЕ в секундах (settle_ms / 1000.0). Делить повторно
            # нельзя: с двойным делением пауза была 0.6 мс вместо 600, и первые
            # буквы уходили в старую раскладку («gланы»).
            time.sleep(self.config.settle)
            self.state.refresh()
            if self.state.current != target:
                self.fixes_skipped += 1
                log.warning(
                    "после паузы раскладка %r, а нужна %r — текст не трогаю",
                    self.state.current, target,
                )
                return False

        # Стираем: слово + разделитель (разделитель уже ушёл в приложение).
        # Backspace от раскладки не зависит, поэтому порядок безопасен.
        self.injector.backspace(len(decision.word) + len(separator))
        self._type_replacement(decision.converted, separator, target, switched)
        if switched and self.config.restore_layout:
            self.state.ensure(original)
            if self.config.settle:
                time.sleep(self.config.settle)
            log.debug("раскладка возвращена в %s", original)
        self.fixes += 1
        log.info(
            "исправлено: %r (%s) -> %r (%s)",
            decision.word,
            decision.layout,
            decision.converted,
            decision.target_layout,
        )
        return True
