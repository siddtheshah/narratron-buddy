# Tic-Tac-Toe (Example Game)

This is the reference pre-defined game package for Narratron. It implements classic 3×3 Tic-Tac-Toe (`version: 2`) using Go `gamesdk` and a passive HTML panel:

- **`game/main.go` & `game/main_test.go`**: Pure Go `gamesdk` definition and unit tests for the 3×3 board state, win/draw detection across all rows, columns, and diagonals, Narratron opponent moves and concessions, `put_stamp`/`remove_stamp` canvas victory crown effects, and `Panel()` bindings.
- **`game/game.json`**: Compiled CEL game declaration exported from `game/main.go` (`go run . -out game.json`).
- **`game/panel.html`**: Passive HTML panel using `<template data-panel-repeat="cells" data-panel-key="index">` and `data-panel-action`/`data-panel-arg-index` bindings for the interactive 3×3 grid and `reset` action.
- **`game/crest.svg`**: Static vector emblem rendered inside the game panel and used as the package cover.
- **`stamps/crown.png`**: Stamp token placed onto the shared canvas when the player wins.
- **`game/game_test.py`**: Python runtime tests verifying board mechanics, turns, victories, concessions, draws, and stamp persistence.
