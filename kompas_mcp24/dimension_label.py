"""API7 IDimensionText. An object's measured NominalValue is always independent of its label."""
from .common import CadError


FIELDS = {"sign", "sign_font", "auto_nominal", "nominal_text", "prefix", "suffix", "text_under"}


def text_value(value, field):
    if not isinstance(value, str) or "\x00" in value:
        raise CadError("invalid_dimension_label", "Поле надписи должно содержать текст.", {"field": field})
    value = value.replace("\r\n", "\n").replace("\r", "\n")
    if field != "text_under" and "\n" in value:
        raise CadError("invalid_dimension_label", "Поле размерной строки должно быть однострочным.", {"field": field})
    return value


def normalize(label):
    if not isinstance(label, dict) or set(label) - FIELDS:
        raise CadError("invalid_dimension_label", "Проверьте поля объекта dimension_label.")
    sign, auto = label.get("sign", 0), label.get("auto_nominal", True)
    if type(sign) is not int or not 0 <= sign <= 2147483647 or type(auto) is not bool:
        raise CadError("invalid_dimension_label", "Нужны номер знака SDK и логический признак auto_nominal.")
    if auto == ("nominal_text" in label):
        raise CadError("invalid_dimension_label", "Поле nominal_text задаётся только при auto_nominal=false "
                       "и обязательно в этом режиме.")
    if (sign > 4) != ("sign_font" in label):
        raise CadError("invalid_dimension_label", "Для кода символа больше 4 укажите его шрифт sign_font.")
    result = {"sign": sign, "auto_nominal": auto}
    for field in ("prefix", "suffix", "text_under"):
        result[field] = text_value(label.get(field, ""), field)
    if not auto:
        result["nominal_text"] = text_value(label["nominal_text"], "nominal_text")
    if sign > 4:
        result["sign_font"] = text_value(label["sign_font"], "sign_font")
        if not result["sign_font"].strip():
            raise CadError("invalid_dimension_label", "Для собственного знака нужен непустой шрифт.")
    return result


def read(text):
    # The returned ITextLine/IText interfaces expose Str in the v24 TLB.
    # Str preserves KOMPAS special-character markup (e.g. @N). Never parse it as a number.
    auto = text.AutoNominalValue
    if type(auto) not in (bool, int) or auto not in (False, True, -1):
        raise ValueError("Не прочитан признак автоматического номинала.")
    label = {"sign": text.Sign, "auto_nominal": bool(auto), "prefix": text.Prefix.Str,
             "suffix": text.Suffix.Str, "text_under": text.TextUnder.Str}
    if not auto:
        label["nominal_text"] = text.NominalText.Str
    if label["sign"] > 4:
        label["sign_font"] = text.SignFont
    return normalize(label)


def read_format(text):
    """Formatting and displayed limits are independent of nominal geometry and label setters."""
    from .native_drawing import sdk_flag

    result = {"style": int(text.Style), "unit": text.Unit.Str, "underline": sdk_flag(text.Underline),
              "rectangle": sdk_flag(text.Rectangle), "brackets": int(text.Brackets),
              "tolerance_on": sdk_flag(text.ToleranceOn), "deviation_on": sdk_flag(text.DeviationOn)}
    if result["tolerance_on"]:
        result["tolerance"] = text.Tolerance
    if result["deviation_on"]:
        result.update(deviation_type=int(text.DeviationType), high=text.HighDeviation.Str, low=text.LowDeviation.Str)
    return result


def write(text, label):
    # A numerical assignment to NominalValue creates a manual text override.
    # Geometry comes from the dimension's extension points or associated curve.
    text.AutoNominalValue = label["auto_nominal"]
    text.Sign = label["sign"]
    if label["sign"] > 4:
        text.SignFont = label["sign_font"]
    text.Prefix.Str, text.Suffix.Str = label["prefix"], label["suffix"]
    text.TextUnder.Str = label["text_under"]
    if not label["auto_nominal"]:
        text.NominalText.Str = label["nominal_text"]
