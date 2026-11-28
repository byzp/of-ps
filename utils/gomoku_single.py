"""单人五子棋终局校验与结算请求去重，不维护联机棋盘。"""

import threading

from config import Config

_locks = {}


def player_lock(player_id):
    return _locks.setdefault(player_id, threading.Lock())


def _winning_stones(board, size):
    winners = set()
    for row in range(size):
        for col in range(size):
            stone = board[row * size + col]
            if not stone:
                continue
            for dr, dc in ((1, 0), (0, 1), (1, 1), (1, -1)):
                end_row, end_col = row + 4 * dr, col + 4 * dc
                if not (0 <= end_row < size and 0 <= end_col < size):
                    continue
                if all(board[(row + step * dr) * size + col + step * dc] == stone
                       for step in range(1, 5)):
                    winners.add(stone)
    return winners


def outcome(req):
    """合法终局返回本人是否获胜，未结束或不合法的棋盘返回None。"""
    size = Config.GOMOKU_BOARD_SIZE
    board = list(req.board)
    if len(board) != size * size or req.self not in (1, 2):
        return None
    if any(stone not in (0, 1, 2) for stone in board):
        return None
    if not (0 <= req.last_row < size and 0 <= req.last_col < size):
        return None
    last = req.last_row * size + req.last_col
    if board[last] != req.self:
        return None
    black, white = board.count(1), board.count(2)
    if black not in (white, white + 1):
        return None
    winners = _winning_stones(board, size)
    if len(winners) > 1:
        return None
    if not winners:
        return False if 0 not in board else None
    winner = next(iter(winners))
    if (winner == 1 and black != white + 1) or (winner == 2 and black != white):
        return None
    if winner == req.self:
        board[last] = 0
        if _winning_stones(board, size):
            return None
    return winner == req.self
