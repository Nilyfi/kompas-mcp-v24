"""Concise notes tied to the v24 sources for the drawing detail callout."""

MAIN = "cm_remote_element.html#remote_element"
CONTROLS = "nastroyka_otrisovki_vynosnogo_elementa.html#set_remote_element"
LETTERING = "237_28_9_1_formirovanie_teksta_.html#vvod_texta_strelka_vzglyada"
AUTOSORT = "239_28_9_3_avtosortirovka_bukve.html#autosortirovka"
UNITS = "48_2_2_edinicy_izmerenija_dliny.html"
VIEW = "cm_create_main_remote_view.html"


def fields(ref):
    """Resolve each note against the current local archive before returning it."""
    metric = {"default": "мм", "document_options": ["мм", "см", "м"], "source": ref(UNITS)}

    def field(name, description, source, *, visible_when=None, options=None, unit=None,
              evidence="documented"):
        data = {"name": name, "description": description, "source": ref(source), "evidence": evidence}
        if visible_when:
            data["visible_when"] = visible_when
        if options:
            data["options"] = options
        if unit:
            data["unit"] = unit
        return data if data["source"] else None

    result = [
        field("Центр контура", "Укажите центр ограничивающего контура. После этого появится фантом обозначения.",
              MAIN, unit=metric),
        field("Форма контура", "Выбор формы определяет поля размеров. Стороны прямоугольной формы идут вдоль осей вида, во фрагменте вдоль абсолютных осей.",
              CONTROLS, options=["Окружность", "Прямоугольник", "Скругленный прямоугольник"]),
        field("Параметр окружности", "Переключает способ задания размера окружности.",
              CONTROLS, visible_when="Форма контура — Окружность", options=["Диаметр", "Радиус"]),
        field("Диаметр", "Диаметр кругового контура.", CONTROLS,
              visible_when="Окружность, выбран Диаметр", unit=metric),
        field("Радиус", "Радиус кругового контура.", CONTROLS,
              visible_when="Окружность, выбран Радиус", unit=metric),
        field("Высота", "Высота прямоугольного контура.", CONTROLS,
              visible_when="Прямоугольник или Скругленный прямоугольник", unit=metric),
        field("Ширина", "Для скругленного прямоугольника поле задаёт расстояние между центрами полуокружностей.",
              CONTROLS, visible_when="Прямоугольник или Скругленный прямоугольник", unit=metric),
        field("Радиус скругления", "Скругление углов прямоугольного контура.", CONTROLS,
              visible_when="Прямоугольник", unit=metric),
        field("Текст", "Поле и фантом показывают сформированную надпись. Щелчок открывает ввод и форматирование. Первое поле содержит букву, второе допускает дополнительные сведения.",
              LETTERING, evidence="linked_analogy"),
        field("Автосортировка", "При включении буквы назначаются автоматически и ручной ввод буквы закрыт. Повторное включение заменяет вручную введённую букву автоматической.",
              LETTERING, options=["Включена", "Выключена"], evidence="linked_analogy"),
        field("Полка", "Выберите направление. Во время построения его также переключает колесо мыши с зажатой Ctrl. Указание точки начала полки завершает создание обозначения.",
              CONTROLS, options=["Вправо", "Влево", "Вверх", "Вниз"]),
        field("Точка начала полки", "Укажите начало полки на чертеже. Для точного размещения можно использовать привязки и геометрический калькулятор.",
              MAIN, unit=metric),
    ]
    return [item for item in result if item]
