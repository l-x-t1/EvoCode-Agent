"""Build local decoding constraints from the same schema the harness enforces.

The model still selects the action, paths, arguments, code, plan and verdict.
The server-side validators and approval policies remain authoritative.
"""


def obj(**fields):
    return {"type": "object", "properties": fields, "required": list(fields),
            "additionalProperties": False}


def array(items, **limits):
    return {"type": "array", "items": items, **limits}


TEXT = {"type": "string"}


def tool_call(spec, batch=False, paths=()):
    types = {"string": TEXT, "array": array(TEXT), "boolean": {"type": "boolean"},
             "int": {"type": "integer"}, "float": {"type": "number"}, "object": {"type": "object"}}
    params = {name: types[t] for name, t in spec.parameters.items() if t in types
              and (not batch or name != "also")}
    from app.core.config import get_settings
    if spec.full_name == "workspace.run_tests" and get_settings().AGENT_FULL_TESTS_ONLY:
        params = {}
    scope = get_settings().AGENT_WRITE_PATHS
    if spec.full_name == "workspace.write_file" and scope:
        params["path"] = {"enum": scope}
        params.pop("create_dirs", None)
    if spec.full_name == "workspace.read_file" and paths:
        params["path"] = {"enum": paths}
        if "also" in params:
            params["also"] = array({"enum": paths}, maxItems=3)
    args = obj(**params)
    args["required"] = list(spec.required)
    action = {} if batch else {"action": {"const": "tool"}}
    return obj(**action, server={"const": spec.server}, tool={"const": spec.name}, args=args)


def available_tools(registry):
    from app.core.config import get_settings
    scope = get_settings().AGENT_WRITE_PATHS
    return [t for t in registry.discover()
            if not (scope is not None and t.full_name == "workspace.delete_file")
            and not (scope == [] and t.full_name == "workspace.write_file")]


def decision_schema(role, registry, permitted=(), paths=()):
    tools = available_tools(registry)
    if role in ("planner", "replanner"):
        step = obj(index={"type": "integer"}, title=TEXT, detail=TEXT, agent={"const": "executor"},
                   tools=array({"enum": [t.full_name for t in tools]}), expected=TEXT)
        return obj(**({"diagnosis": TEXT} if role == "replanner" else {}),
                   steps=array(step, minItems=1))
    if role == "reviewer":
        return obj(verdict={"enum": ["pass", "fail"]}, summary=TEXT, reasons=array(TEXT))
    selected = [t for t in tools if t.full_name in permitted]
    variants = [] if selected else [obj(action={"const": "done"}, summary=TEXT)]
    tools = selected or tools
    variants.extend(tool_call(t, paths=paths) for t in tools)
    reads = [tool_call(t, True, paths) for t in tools
             if t.server == "workspace" and t.name in ("read_file", "search_code", "list_dir")]
    if reads and len(paths) >= 2:
        variants.append(obj(action={"const": "parallel"},
                            calls=array({"oneOf": reads}, minItems=2, maxItems=4)))
    return {"oneOf": variants}
