from flask import Blueprint, current_app, redirect, render_template

pages_bp = Blueprint("pages", __name__)


@pages_bp.get("/")
def dashboard():
    from core.setup_mode import needs_setup
    if needs_setup(current_app.cfg):
        return redirect("/setup")
    return render_template("dashboard.html")


@pages_bp.get("/config")
def config_page():
    return render_template("config.html")


@pages_bp.get("/flights")
def flights_page():
    return render_template("flights.html")


@pages_bp.get("/flights/unknowns")
def flights_unknowns_page():
    return render_template("flights_unknowns.html")


@pages_bp.get("/display")
def display_page():
    return render_template("display.html")


@pages_bp.get("/flights/stats/<date>")
def flights_stats_day(date):
    return render_template("flights_stats_day.html", date=date)


@pages_bp.get("/about")
def about_page():
    return render_template("about.html")


@pages_bp.get("/feedback")
def feedback_page():
    from utilities.support import KINDS
    return render_template("feedback.html", kinds=KINDS)
