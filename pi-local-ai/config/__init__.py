"""Configuration data + shared constants (JSON files and :mod:`config.persona`).

This package holds data rather than logic: ``wake.json`` (唤醒词),
``radar_calibration.json``, ``doubao.json`` (凭据) and :mod:`config.persona`
(小康人设).  Keeping it a real package (instead of relying on an implicit
namespace package) means ``from config.persona import ...`` works from every
entry point that has the project root on ``sys.path`` -- ``python -m
assistant.app``, ``tools/*.py`` and ``test_doubao_ws.py`` all do.
"""
