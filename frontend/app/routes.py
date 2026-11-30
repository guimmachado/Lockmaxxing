from flask import redirect, render_template, url_for, session, jsonify, request


def register_routes(app):
    @app.route("/")
    def index():
        return redirect(url_for("login"))

    @app.route("/login")
    def login():
        return render_template("login.html")

    @app.route("/logs")
    def home():
        return render_template("logs.html")

    @app.route("/profile")
    def profile():
        user_id = session.get('user_id', 1)
        user_gestures = get_user_gestures_from_db(user_id)
        return render_template("profile.html", user_gestures=user_gestures)

    @app.route("/settings")
    def settings():
        return render_template("settings.html")

    # --- API Endpoints ---

    @app.route("/api/gestures", methods=['GET'])
    def api_gestures():
        user_id = session.get('user_id', 1)
        # TODO: Query database/S3 for the user's active gesture slots (1, 2, 3)
        # Returns a dictionary mapping slot IDs to their public image URLs
        return jsonify({
            "gestures": {
                "1": None,
                "2": None,
                "3": None
            }
        }), 200

    @app.route("/api/status", methods=['GET'])
    def api_status():
        user_id = session.get('user_id', 1)
        # TODO: Check system health and count how many gesture slots are active for this user
        return jsonify({
            "system_active": True,
            "status_text": "Active",
            "username": session.get('username', 'Demo User'),
            "active_slots": 0,
            "total_slots": 3
        }), 200

    @app.route("/api/logs", methods=['GET'])
    def api_logs():
        user_id = session.get('user_id', 1)
        # TODO: Query access logs from database for this user
        return jsonify({
            "logs": [
                {"timestamp": "2026-06-06 14:32:10", "status": "Success", "gesture_id": 1, "details": "Matched slot 1"},
                {"timestamp": "2026-06-06 12:15:04", "status": "Failed", "gesture_id": 2, "details": "Confidence score too low"}
            ]
        }), 200

    @app.route("/api/change-password", methods=['POST'])
    def api_change_password():
        user_id = session.get('user_id', 1)
        data = request.get_json() or {}
        current_password = data.get('current_password')
        new_password = data.get('new_password')

        if not current_password or not new_password:
            return jsonify({"success": False, "error": "Missing fields"}), 400

        # TODO: Verify current password against database and update with new hashed password
        return jsonify({"success": True, "message": "Password successfully updated!"}), 200


def get_user_gestures_from_db(user_id):
    return {}