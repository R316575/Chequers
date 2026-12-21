import os
import uuid
import threading
import time
from flask import Flask, render_template, request, jsonify
from flask_socketio import SocketIO, emit, join_room
import json

app = Flask(__name__, static_folder='static', template_folder='static')
app.json.sort_keys = False
app.config['SECRET_KEY'] = os.environ.get('SECRET_KEY', 'chequers-secret-key-12345')
socketio = SocketIO(app, cors_allowed_origins="*")

# --- MEMORY DATABASE FOR ACTIVE GAMES ---
ACTIVE_GAMES = {} 
LEADERBOARD_FILE = 'leaderboard.json'

def load_leaderboard():
    if not os.path.exists(LEADERBOARD_FILE):
        return {}
    try:
        with open(LEADERBOARD_FILE, 'r') as f:
            return json.load(f)
    except (json.JSONDecodeError, IOError):
        return {}

class PriorityQueue:
    def __init__(self):
        self.queue = []

    def enqueue(self, player, wins):
        self.queue.append((wins, player))
        self.queue.sort(reverse=True)  # Keeps highest wins at index 0

    def dequeue(self):
        return self.queue.pop(0) if self.queue else None

def record_win(username):
    if not username or username == "Waiting...":
        return
    scores = load_leaderboard()
    scores[username] = scores.get(username, 0) + 1

    pq = PriorityQueue()
    for player, wins in scores.items():
        pq.enqueue(player, wins)

    ranked = {}
    while pq.queue:
        wins, player = pq.dequeue()
        ranked[player] = wins

    with open(LEADERBOARD_FILE, 'w') as f:
        json.dump(ranked, f, indent=4)

class Piece:
    """Base class representing a Chequers counter."""
    def __init__(self, colour):
        self.colour = colour  # "R" or "W"

    def get_directions(self):
        raise NotImplementedError("Subclasses must implement get_directions()")

    def get_symbol(self):
        raise NotImplementedError("Subclasses must implement get_symbol()")

    def is_king(self):
        return False


class RegularPiece(Piece):
    """Standard piece restricted to forward diagonal movement."""
    def get_directions(self):
        return [(-1, -1), (-1, 1)] if self.colour == "R" else [(1, -1), (1, 1)]

    def get_symbol(self):
        return "r" if self.colour == "R" else "w"


class KingPiece(Piece):
    """Promoted piece capable of moving and capturing in all four diagonal directions."""
    def get_directions(self):
        return [(-1, -1), (-1, 1), (1, -1), (1, 1)]

    def get_symbol(self):
        return "R" if self.colour == "R" else "W"

    def is_king(self):
        return True


class Board:
    """Manages the 8x8 multi-dimensional grid composed of Piece objects."""
    def __init__(self):
        self.board = [[None for _ in range(8)] for _ in range(8)]
        self.w_score = 0
        self.r_score = 0
        self.current_turn = "R"
        self.last_event = None
        self.forfeit_winner = None
        self.last_seen = {"R": time.time(), "W": time.time()}
        self.disconnect_start = None
        self.disconnected_player = None
        self.timeout_result = None
        self.event_id = 0
        self.turn_start_time = None
        self.turn_duration = 45
        self.extra_time_left = {"R": 1, "W": 1}
        self.afk_winner = None
        self.score_saved = False
        self.initialise_board()

    def initialise_board(self):
        """Dynamically instantiates RegularPiece objects on dark squares."""
        for row in range(8):
            for col in range(8):
                if (row + col) % 2 == 1:
                    if row < 3:
                        self.board[row][col] = RegularPiece("W")
                    elif row > 4:
                        self.board[row][col] = RegularPiece("R")

    def to_grid(self):
        """Serialises the 2D array of Piece objects into strings for JSON transport."""
        return [
            [cell.get_symbol() if cell is not None else " " for cell in row]
            for row in self.board
        ]

    def switch_turn(self):
        self.current_turn = "W" if self.current_turn == "R" else "R"
        self.turn_start_time = time.time()
        self.turn_duration = 45

    def check_forced_capture(self, player):
        """Uses polymorphic get_directions() to detect mandatory jumps."""
        for row in range(8):
            for col in range(8):
                piece = self.board[row][col]
                if piece is not None and piece.colour == player:
                    for dr, dc in piece.get_directions():
                        mid_r, mid_c = row + dr, col + dc
                        end_r, end_c = row + 2 * dr, col + 2 * dc
                        if 0 <= end_r < 8 and 0 <= end_c < 8:
                            target = self.board[mid_r][mid_c]
                            if target is not None and target.colour != player and self.board[end_r][end_c] is None:
                                return True
        return False

    def validate_and_move(self, r, c, nr, nc, player):
        piece = self.board[r][c]
        if piece is None or piece.colour != player:
            return False, "That is not your piece!"
        if self.board[nr][nc] is not None:
            return False, "Target space is occupied."

        dr, dc = nr - r, nc - c
        is_capture = abs(dr) == 2 and abs(dc) == 2
        is_step = abs(dr) == 1 and abs(dc) == 1
        has_forced = self.check_forced_capture(player)

        if has_forced and not is_capture:
            return False, "Invalid Move! A forced capture option is available."

        # Polymorphic direction validation
        valid_dirs = piece.get_directions()
        step_dir = (dr // 2, dc // 2) if is_capture else (dr, dc)
        if step_dir not in valid_dirs:
            return False, f"Normal {'Red' if player == 'R' else 'White'} pieces can only move forwards."

        player_name = "Red" if player == "R" else "White"
        event_msg = None

        if is_step:
            self.board[nr][nc] = piece
            self.board[r][c] = None
        elif is_capture:
            mid_r, mid_c = r + dr // 2, c + dc // 2
            enemy_piece = self.board[mid_r][mid_c]
            if enemy_piece is None or enemy_piece.colour == player:
                return False, "Invalid jump selection."

            self.board[nr][nc] = piece
            self.board[r][c] = None
            self.board[mid_r][mid_c] = None
            if player == "R":
                self.r_score += 1
            else:
                self.w_score += 1
            event_msg = f" {player_name} captured a piece!"
        else:
            return False, "Pieces can only move diagonally 1 or 2 squares."

        # Polymorphic promotion: replace RegularPiece with a newly instantiated KingPiece
        if not piece.is_king():
            if (player == "R" and nr == 0) or (player == "W" and nr == 7):
                self.board[nr][nc] = KingPiece(player)
                event_msg = f" {player_name} piece promoted to King!"

        if event_msg:
            self.event_id += 1
            self.last_event = event_msg

        self.switch_turn()
        return True, "Success"

    def check_no_moves(self, player):
        """Checks whether a player has any legal steps or captures remaining."""
        if self.check_forced_capture(player):
            return False

        for r in range(8):
            for c in range(8):
                piece = self.board[r][c]
                if piece is not None and piece.colour == player:
                    for dr, dc in piece.get_directions():
                        nr, nc = r + dr, c + dc
                        if 0 <= nr < 8 and 0 <= nc < 8 and self.board[nr][nc] is None:
                            return False
        return True

    def calculate_disconnect_winner(self):
        if self.r_score > self.w_score:
            return f"Red (By captures: {self.r_score} vs {self.w_score})"
        elif self.w_score > self.r_score:
            return f"White (By captures: {self.w_score} vs {self.r_score})"
        else:
            return f"Draw (Equal captures: {self.r_score} vs {self.w_score})"




# --- HTTP ROUTES ---
@app.route('/')
def index():
    return render_template('index.html')

@app.route('/api/create_room', methods=['POST'])
def api_create_room():
    data = request.get_json() or {}
    username = data.get('username', 'Player 1')[:12]
    room = str(uuid.uuid4())[:5].upper()
    
    ACTIVE_GAMES[room] = {
        'board': Board(),
        'players': {'user_1': {'name': username, 'color': 'R'}},
        'started': False
    }
    return jsonify({'room_code': room, 'color': 'R'})

@app.route('/api/join_room', methods=['POST'])
def api_join_room():
    data = request.get_json() or {}
    username = data.get('username', 'Player 2')[:12]
    room = data.get('room_code', '').upper()
    
    if room in ACTIVE_GAMES:
        game_info = ACTIVE_GAMES[room]
        if len(game_info['players']) >= 2:
            return jsonify({'success': False, 'error': 'Room is full!'}), 400
            
        game_info['players']['user_2'] = {'name': username, 'color': 'W'}
        game_info['started'] = True
        game_info['board'].last_seen['W'] = time.time()
        return jsonify({'success': True, 'room_code': room, 'color': 'W'})
    return jsonify({'success': False, 'error': 'Invalid Room Code.'}), 400


@app.route('/api/extend_time', methods=['POST'])
def api_extend_time():
    data = request.get_json() or {}
    room = data.get('room_code', '').upper()
    color = data.get('color', '').upper()

    if room not in ACTIVE_GAMES:
        return jsonify({'error': 'Room not found'}), 404

    board_obj = ACTIVE_GAMES[room]['board']
    if board_obj.current_turn != color:
        return jsonify({'error': 'Not your turn'}), 400
    if board_obj.extra_time_left.get(color, 0) <= 0:
        return jsonify({'error': 'No extra time remaining'}), 400

    board_obj.extra_time_left[color] -= 1
    board_obj.turn_duration += 30
    player_name = "Red" if color == "R" else "White"
    board_obj.event_id += 1
    board_obj.last_event = f" {player_name} requested +30s extra time!"
    return jsonify({'success': True})

@app.route('/api/get_game_state', methods=['GET'])
def api_get_game_state():
    room = request.args.get('room_code', '').upper()
    caller_color = request.args.get('color', '').upper()
    if room in ACTIVE_GAMES:
        game_info = ACTIVE_GAMES[room]
        board_obj = game_info['board']
        p_vals = list(game_info['players'].values())
        
        r_name = p_vals[0]['name'] if len(p_vals) > 0 else "Host"
        w_name = p_vals[1]['name'] if len(p_vals) > 1 else "Waiting..."
        now = time.time()

        # 1. Update heartbeat for whichever player is currently polling
        if caller_color in ("R", "W"):
            board_obj.last_seen[caller_color] = now
            if board_obj.disconnected_player == caller_color:
                board_obj.disconnected_player = None
                board_obj.disconnect_start = None

        # 2. Check if the opponent has dropped (> 5 seconds without a heartbeat)
        disconnect_remaining = None
        disconnected_name = None

        if game_info['started'] and not any([board_obj.forfeit_winner, board_obj.timeout_result, board_obj.afk_winner]):
            opponent = "W" if caller_color == "R" else ("R" if caller_color == "W" else None)
            if opponent and (now - board_obj.last_seen[opponent] > 5.0):
                if board_obj.disconnect_start is None:
                    board_obj.disconnect_start = now
                    board_obj.disconnected_player = opponent

                elapsed = now - board_obj.disconnect_start
                disconnect_remaining = max(0, int(30 - elapsed))
                disconnected_name = w_name if opponent == "W" else r_name

                if disconnect_remaining == 0:
                    board_obj.timeout_result = board_obj.calculate_disconnect_winner()

        # 3. AFK Turn Timer check (paused while an opponent is actively disconnected)
        turn_remaining = None
        if game_info['started'] and not any([board_obj.forfeit_winner, board_obj.timeout_result, board_obj.afk_winner]):
            if board_obj.turn_start_time is None:
                board_obj.turn_start_time = now

            if board_obj.disconnect_start is None:
                elapsed_turn = now - board_obj.turn_start_time
                turn_remaining = max(0, int(board_obj.turn_duration - elapsed_turn))
                if turn_remaining == 0:
                    board_obj.afk_winner = board_obj.calculate_disconnect_winner()



        winner = None
        if board_obj.forfeit_winner: winner = board_obj.forfeit_winner
        elif board_obj.afk_winner: winner = board_obj.afk_winner
        elif board_obj.timeout_result: winner = board_obj.timeout_result
        elif board_obj.r_score == 12 or board_obj.check_no_moves("W"): winner = "Red"
        elif board_obj.w_score == 12 or board_obj.check_no_moves("R"): winner = "White"

        # Save the win to leaderboard.json exactly once
        if winner and not board_obj.score_saved:
            board_obj.score_saved = True
            if winner.startswith("Red"):
                record_win(r_name)
            elif winner.startswith("White"):
                record_win(w_name)
        
        return jsonify({
            'started': game_info['started'],
            'turn': board_obj.current_turn,
            'r_name': r_name,
            'w_name': w_name,
            'board': board_obj.to_grid(),  # <--- CHANGE THIS LINE
            'r_score': board_obj.r_score,
            'w_score': board_obj.w_score,
            'winner': winner,
            'forfeited': bool(board_obj.forfeit_winner),
            'last_event': board_obj.last_event,
            'event_id': board_obj.event_id,
            'disconnected_name': disconnected_name,
            'disconnect_remaining': disconnect_remaining,
            'turn_remaining': turn_remaining,
            'extra_time_left': board_obj.extra_time_left
        })
    return jsonify({'error': 'Invalid Room Code'}), 404


@app.route('/api/make_move', methods=['POST'])
def api_make_move():
    data = request.get_json() or {}
    room = data.get('room_code', '').upper()
    player_color = data.get('color')
    
    if room not in ACTIVE_GAMES: 
        return jsonify({'error': 'Room not found'}), 404
        
    game_info = ACTIVE_GAMES[room]
    board_obj = game_info['board']
    
    if board_obj.current_turn != player_color:
        return jsonify({'error': "It's not your turn yet!"})
        
    success, msg = board_obj.validate_and_move(data['r'], data['c'], data['nr'], data['nc'], player_color)
    if not success:
        return jsonify({'error': msg})
        
    return jsonify({'success': True})

@app.route('/api/quit_game', methods=['POST'])
def api_quit_game():
    data = request.get_json() or {}
    room = data.get('room_code', '').upper()
    quitting_color = data.get('color')

    if room not in ACTIVE_GAMES:
        return jsonify({'error': 'Room not found'}), 404

    board_obj = ACTIVE_GAMES[room]['board']
    # If Red quits, White wins; if White quits, Red wins
    board_obj.forfeit_winner = "White" if quitting_color == "R" else "Red"
    return jsonify({'success': True})

@socketio.on('join_game')
def on_join(data): pass

@socketio.on('make_move')
def on_move(data): pass

@socketio.on('disconnect')
def on_disconnect(): pass

@app.route('/raw_scores')
def raw_scores():
    return jsonify(load_leaderboard())

if __name__ == '__main__':
    socketio.run(app, debug=True)
