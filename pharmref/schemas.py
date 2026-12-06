import math


def object_schema(properties, required=()):
    return {"type": "object", "properties": properties, "required": list(required),
            "additionalProperties": False}


def choice(*values):
    return {"type": "string", "enum": list(values)}


def validate(schema, arguments):
    """Validate the small JSON Schema subset used by this project's tools."""
    if not isinstance(arguments, dict):
        raise ValueError("invalid_arguments")
    properties = schema["properties"]
    if set(arguments) - properties.keys() or set(schema["required"]) - arguments.keys():
        raise ValueError("invalid_arguments")
    for key, value in arguments.items():
        rule = properties[key]
        kind = rule["type"]
        valid = (
            (kind == "string" and isinstance(value, str))
            or (kind == "integer" and type(value) is int)
            or (kind == "number" and type(value) in (int, float))
        )
        if not valid:
            raise ValueError("invalid_arguments")
        if kind != "string":
            if not rule.get("minimum", -math.inf) <= value <= rule.get("maximum", math.inf):
                raise ValueError("invalid_arguments")
            if not math.isfinite(value):
                raise ValueError("invalid_arguments")
        if "enum" in rule and value not in rule["enum"]:
            raise ValueError("invalid_arguments")
        if "maxLength" in rule and len(value) > rule["maxLength"]:
            raise ValueError("invalid_arguments")
