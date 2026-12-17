"""Offline v24 command cards, with optional, explicitly selected help archives."""

from __future__ import annotations

import re
import zipfile
from functools import cached_property
from html.parser import HTMLParser
from pathlib import Path

from .common import CadError


HELP = "https://help.ascon.ru/KOMPAS/24/ru-RU/"
SDK = "https://help.ascon.ru/KOMPAS_SDK/24/ru-RU/"
STYLES = SDK + "ksapi_kscurvestyleenum.html"
OBJECTS = SDK + "ksapi_idrawingcontainer_methods.html"


def card(operation, title, keywords, command, parameters, verify, source, stage="initial"):
    return {"operation": operation, "title": title, "keywords": keywords.split(),
            "command": command, "parameters": parameters, "verify": verify,
            "source": source, "version": 24, "status": "documented", "stage": stage}


CARDS = (
    card("assembly_simplification", "Упрощения на сборочном чертеже",
         "упрощ упрост упрощение упрощённый упрощать кромки фаски скругления сборочный деталировка",
         "Сопоставить элемент на сборочном чертеже и чертеже детали. Определить, в каких видах излишняя подробность мешает чтению.",
         "Отметить исходник, представление элемента и затронутые виды. Мелкие фаски, скругления и проточки допускается опускать по ГОСТ Р 2.109-2023, п. 7.2.2.",
         "Сверить с исходной моделью оставшиеся границы деталей, посадки и полости. Записать основание упрощения в provenance операции.",
         "https://protect.gost.ru/gost/details/b88d9f1e-79f8-43ec-ba93-23fb5696d1bb", "navigator_only"),
    card("hatch", "Штриховка области с учётом пустот",
         "штриховка штрихов заштрих канавк остров полост пустот пустая hatch",
         "Черчение → Штриховка. Укажите внутреннюю точку нужной области.",
         "Внешний контур, внутренние петли, материал, угол и шаг. Для автопоиска подходят Основная и Для линии обрыва.",
         "Заново прочитать тип IHatch, угол, шаг и границы. Сверить металл и пустоты по петлям.",
         HELP + "ca2063719.html"),
    card("spline", "Плавная граница местного разреза",
         "сплайн плавн границ обрыв местный spline",
         "Построить интерполяционный сплайн по характерным точкам.",
         "Точки в порядке обхода. Для границы автоматической штриховки выбрать Для линии обрыва.",
         "Прочитать тип, интерполяционные точки и стиль. Проверить концы у смежных кромок.",
         STYLES),
    card("circle", "Окружность по центру и радиусу", "окружност круг радиус circle",
         "Окружность → Центр и радиус.", "Центр и положительный радиус в миллиметрах, стиль.",
         "Повторно выбрать окружность и сверить центр, радиус и стиль.", OBJECTS),
    card("center_mark", "Оси окружности и обозначение центра",
         "оси осями осев центр крестик center_mark",
         "Для окружности выбрать С осями либо поставить штатное обозначение центра.",
         "Указать исходную окружность, вид и направления осей.",
         "Проверить привязку к центру и каждую ось. Сверить направления с заданными.",
         HELP + "cm_centre_marker.html"),
    card("arc", "Дуга через три точки", "дуга дугу дуги хорд arc",
         "Дуга по трём точкам. Задать концы и точку на нужной ветви.",
         "Начало, промежуточная точка, конец, стиль.",
         "Проверить тип, радиус, концы и принадлежность промежуточной точки прочитанной ветви.", OBJECTS),
    card("line", "Отрезок по двум точкам", "отрезок отрезк линия линию кромка line",
         "Отрезок. Ввести координаты начала и конца.", "Две точки в миллиметрах вида, стиль.",
         "Сверить тип и обе точки после завершения команды.", OBJECTS),
    card("position_leader", "Обозначение позиции детали",
         "позиция позицию позиционно позици выноск полка номер position_leader",
         "Обозначения → Обозначение позиции.", "Точка указания, положение полки и текст позиции.",
         "Прочитать текст полки и проверить, на какую деталь попадает точка указания.",
         HELP + "cm_positionleader.html"),
    card("dimension", "Размер на чертеже", "размер размерами диаметральн радиальн линейный размерная наконечники dimension",
         "Линейный, радиальный или диаметральный размер.", "Опоры, направление и положение размерной линии.",
         "Прочитать kind, nominal_value и dimension_label.auto_nominal. У линейного размера проверить arrow_type1 и arrow_type2.",
         SDK + "objtypes.html"),
    card("angular_dimension", "Угловой размер", "угол угловой угловая градусы угловые angular_dimension",
         "Поставить угловой размер между двумя лучами.", "Вершина center, точки start и end на лучах, position для размерной дуги.",
         "Сверить численный угол и режим размерной надписи. У диаграммы с разными масштабами осей видимый угол и расчётный угол различаются.",
         HELP + "cm_dima.html"),
    card("leader", "Стрелка оси или направления движения", "стрелка стрелки острие движение скорость координат осей оси без полки вектор leader",
         "Линия-выноска без полки.", "Конец без наконечника в shelf, остриё в branches=[[[x,y]]], shelf_direction=none, arrow_type=arrow.",
         "Перечитать один объект leader, точки, тип наконечника и отсутствие полки.", HELP + "cm_leader.html"),
    card("drawing_text", "Надпись чертёжным шрифтом ГОСТ", "шрифт гост курсив надпись текст чертежный drawing_text",
         "Создать отдельную надпись drawing_text.", "Задать position, text и высоту на листе. По умолчанию GOST type AU, italic=true.",
         "Перечитать имя и начертание в свойствах компонентов текста.", HELP + "cm_text.html"),
    card("fillet", "Скругление двух кромок", "скругл сопряж касат fillet",
         "Скругление. Выбрать обе кромки и ветвь.", "Радиус, кромки, условия касания.",
         "Проверить касание, радиус и отсутствие лишних концов.", OBJECTS, "navigator_only"),
    card("threaded_hole", "Торцевой вид резьбового отверстия",
         "резьба резьбу резьбы резьбово отверстие торцев threaded_hole",
         "Сервисные инструменты → Отверстия и резьбы → Отверстие простое. Включить резьбу и вид сверху.",
         "Номинальный диаметр и шаг брать из деталировки. Различать размеры изображения и обозначение резьбы.",
         "Повторно открыть параметры макроэлемента. Сверить тип отверстия, номинал, шаг и вид.",
         "ServiceTools_ru-RU.zip / idd_help_simple_hole.html", "navigator_only"),
    card("view_arrow", "Стрелка направления взгляда", "стрелка взгляда направление стрелку view_arrow",
         "Стрелка взгляда. Первой точкой задать остриё.", "Остриё, направление и буква вида.",
         "Сверить сторону стрелки и связь подписи вида с обозначением.",
         HELP + "cm_viewpointer.html"),
    card("cut_line", "Линия разреза или сечения", "секущая секущей сечение б-б cut_line",
         "Линия разреза/сечения. Указать концы и сторону стрелок.", "Трасса и сторона взгляда, буквы сечения.",
         "Заново выбрать обозначение и сверить обе стрелки с изображением сечения.",
         HELP + "idd_cutline.html", "navigator_only"),
)


EXAMPLES = {
    "line": {"id":"edge", "op":"line", "start":[0,0], "end":[12,0], "style":"Основная"},
    "circle": {"id":"disk", "op":"circle", "center":[0,0], "radius":2.25, "style":"Основная"},
    "arc": {"id":"nose", "op":"arc", "start":[0,1], "through":[-1,0], "end":[0,-1]},
    "spline": {"id":"break", "op":"spline", "points":[[0,0],[1,2],[3,3]], "style":"Для линии обрыва"},
    "center_mark": {"id":"disk.axes", "op":"center_mark", "target":"disk", "axes":["horizontal","vertical"]},
    "hatch": {"id":"disk.fill", "op":"hatch", "outer":["disk"], "islands":[], "seed":[0,0.8],
              "angle_deg":45, "spacing_mm":1.25},
    "position_leader": {"id":"pos.1", "op":"position_leader", "tip":[8,4], "shelf":[14,10], "text":"1"},
    "dimension": {"id":"width", "op":"dimension", "kind":"linear", "start":[0,0], "end":[12,0],
                  "orientation":"horizontal", "position":[6,4]},
}


def command_card(operation):
    for item in CARDS:
        if item["operation"] == operation:
            export = {k: v for k, v in item.items() if k != "keywords"}
            if operation in EXAMPLES:
                export["example_operation"] = EXAMPLES[operation]
            return export
    return None


class ArticleText(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.content, self.heading = [], []
        self.hidden = 0
        self.in_title = False

    def handle_starttag(self, tag, attrs):
        if tag in ("script", "style"):
            self.hidden += 1
        if tag == "title":
            self.in_title = True

    def handle_endtag(self, tag):
        if tag in ("script", "style"):
            self.hidden = max(0, self.hidden - 1)
        if tag == "title":
            self.in_title = False

    def handle_data(self, text):
        if not self.hidden:
            (self.heading if self.in_title else self.content).append(text)


def terms(text):
    raw = re.findall(r"[\w-]+", text.casefold().replace("ё", "е"))
    stop = {"как", "что", "чтобы", "есть", "была", "были", "потом", "мне", "команда", "команду"}
    return [word for word in raw if len(word) > 1 and word not in stop]


class Navigator:
    def __init__(self, archives=()):
        self.archives = tuple(Path(p) for p in archives)

    @cached_property
    def _articles(self):
        articles, warnings = [], []
        for path in self.archives:
            try:
                with zipfile.ZipFile(path) as archive:
                    total = 0
                    for member in archive.infolist():
                        if not member.filename.lower().endswith((".html", ".htm")) or member.file_size > 1_048_576:
                            continue
                        total += member.file_size
                        if total > 160_000_000:
                            warnings.append(f"Проиндексирована часть архива {path.name}.")
                            break
                        parsed = ArticleText()
                        parsed.feed(archive.read(member).decode("utf-8-sig", errors="replace"))
                        title = " ".join(" ".join(parsed.heading).split())
                        body = " ".join(" ".join(parsed.content).split())
                        articles.append((path.name, member.filename, title, body[:16000]))
            except (OSError, ValueError, zipfile.BadZipFile, RuntimeError) as exc:
                warnings.append(f"{path.name}: {type(exc).__name__}")
        return articles, warnings

    def search(self, task: str, version: int = 24, limit: int = 5):
        if version != 24:
            raise CadError("unsupported_version", "Каталог относится к КОМПАС-3D v24.")
        if not 1 <= limit <= 20 or not task.strip() or len(task) > 2000:
            raise CadError("invalid_query", "Нужны текст запроса и limit от 1 до 20.")
        query = terms(task)
        ranked = []
        verbs = {"заштрих": "hatch", "штрихова": "hatch", "скруглит": "fillet"}
        requested = {kind for stem, kind in verbs.items() if any(q.startswith(stem) for q in query)}
        for item in CARDS:
            tokens = terms(" ".join(item["keywords"]) + " " + item["title"])
            matched = [q for q in query if any(q == t or (len(t) >= 4 and (t in q or q in t)) for t in tokens)]
            score = len(matched) + (5 if item["operation"] == task.strip() else 0)
            if item["operation"] in requested:
                score += 3
            if score:
                ranked.append((score, item))
        ranked.sort(key=lambda row: -row[0])
        articles, warnings = self._articles
        found = []
        for archive, member, title, body in articles:
            name, text = title.casefold().replace("ё", "е"), body.casefold().replace("ё", "е")
            score = sum((3 if q in name else 0) + (1 if q in text else 0) for q in query)
            if score:
                offset = min((text.find(q) for q in query if q in text), default=0)
                start = max(0, offset - 70)
                found.append((score, {"archive": archive, "member": member, "title": title,
                                      "excerpt": body[start:start + 350]}))
        found.sort(key=lambda row: -row[0])
        return {"version": 24, "cards": [command_card(c["operation"]) for _, c in ranked[:limit]],
                "articles": [a for _, a in found[:limit]], "warnings": warnings}
