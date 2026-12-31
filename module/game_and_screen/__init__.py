from module.game_and_screen.game import Game
from module.game_and_screen.screen import Screen
from module.logger import log

game_process = Game(logger=log)

screen = Screen(game=game_process)
