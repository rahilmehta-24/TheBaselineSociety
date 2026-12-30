"""Tournament CSV bulk participant import routes."""

from flask import (
    flash,
    jsonify,
    redirect,
    request,
    url_for,
)

from app.core.security import (
    check_tournament_ownership,
    get_current_user,
    login_required,
    role_required,
)
from app.domain.models import (
    ParticipantImportBatch,
    Tournament,
)


from app.web.controllers.tournament import tournament_bp


@tournament_bp.route("/tournaments/<slug>/import/template", methods=["GET"])
@tournament_bp.route("/t/<slug>/import/template", methods=["GET"])
@login_required
@role_required("organizer", "admin", "superadmin")
def download_csv_template(slug):
    """Download the official participant bulk import CSV template."""
    tournament = Tournament.query.filter_by(url_slug=slug).first_or_404()
    check_tournament_ownership(tournament)
    from app.services.bulk_import_service import generate_csv_template
    from flask import Response

    csv_data = generate_csv_template(tournament)
    return Response(
        csv_data,
        mimetype="text/csv",
        headers={
            "Content-Disposition": f"attachment; filename=Participant_Import_Template_{tournament.url_slug}.csv"
        },
    )


@tournament_bp.route("/tournaments/<slug>/import/upload", methods=["POST"])
@tournament_bp.route("/t/<slug>/import/upload", methods=["POST"])
@login_required
@role_required("organizer", "admin", "superadmin")
def upload_csv_preview(slug):
    """Upload CSV file, perform validation, and return preview/results."""
    tournament = Tournament.query.filter_by(url_slug=slug).first_or_404()
    check_tournament_ownership(tournament)
    current_u = get_current_user()

    is_json = request.is_json or "application/json" in request.headers.get("Accept", "")

    if "csv_file" not in request.files:
        if is_json:
            return jsonify({"success": False, "message": "No file uploaded."}), 400
        flash("Please select a CSV file to upload.", "error")
        return redirect(url_for("tournament.manage_tournament", slug=slug) + "#import")

    file = request.files["csv_file"]
    if not file or not file.filename:
        if is_json:
            return jsonify({"success": False, "message": "No file selected."}), 400
        flash("No file selected.", "error")
        return redirect(url_for("tournament.manage_tournament", slug=slug) + "#import")

    ext = file.filename.rsplit(".", 1)[-1].lower() if "." in file.filename else ""
    if ext != "csv":
        if is_json:
            return jsonify({"success": False, "message": "Only .csv files are supported."}), 400
        flash("Invalid file format. Only .csv files are supported.", "error")
        return redirect(url_for("tournament.manage_tournament", slug=slug) + "#import")

    file_bytes = file.read()
    if not file_bytes or not file_bytes.strip():
        if is_json:
            return jsonify({"success": False, "message": "The uploaded CSV file is empty."}), 400
        flash("The uploaded CSV file is empty.", "error")
        return redirect(url_for("tournament.manage_tournament", slug=slug) + "#import")

    from app.services.bulk_import_service import validate_and_parse_csv

    try:
        results = validate_and_parse_csv(
            tournament=tournament,
            file_bytes=file_bytes,
            original_filename=file.filename,
            organizer_id=current_u.id,
        )
        if is_json:
            return jsonify(
                {
                    "success": True,
                    "batch_id": results["batch_id"],
                    "total_rows": results["total_rows"],
                    "valid_count": results["valid_count"],
                    "invalid_count": results["invalid_count"],
                    "duplicate_count": results["duplicate_count"],
                    "preview_valid": results["preview_valid"],
                    "preview_errors": results["preview_errors"],
                    "valid_rows": results["valid_rows"],
                }
            )

        flash(
            f"CSV parsed: {results['valid_count']} valid, {results['invalid_count']} invalid, {results['duplicate_count']} duplicates.",
            "success" if results["valid_count"] > 0 else "warning",
        )
        return redirect(
            url_for("tournament.manage_tournament", slug=slug, batch_id=results["batch_id"])
            + "#import"
        )
    except Exception as e:
        if is_json:
            return jsonify({"success": False, "message": str(e)}), 400
        flash(f"CSV Validation Error: {str(e)}", "error")
        return redirect(url_for("tournament.manage_tournament", slug=slug) + "#import")


@tournament_bp.route("/tournaments/<slug>/import/confirm", methods=["POST"])
@tournament_bp.route("/t/<slug>/import/confirm", methods=["POST"])
@login_required
@role_required("organizer", "admin", "superadmin")
def confirm_csv_import(slug):
    """Execute import of valid rows for a pending batch."""
    tournament = Tournament.query.filter_by(url_slug=slug).first_or_404()
    check_tournament_ownership(tournament)
    current_u = get_current_user()

    is_json = request.is_json or "application/json" in request.headers.get("Accept", "")

    batch_id = request.form.get("batch_id", type=int)
    valid_rows = None

    if not batch_id and is_json:
        data = request.get_json(silent=True) or {}
        batch_id = data.get("batch_id")
        valid_rows = data.get("valid_rows")

    if not batch_id:
        if is_json:
            return jsonify({"success": False, "message": "Batch ID is required."}), 400
        flash("Missing batch ID.", "error")
        return redirect(url_for("tournament.manage_tournament", slug=slug) + "#import")

    batch = ParticipantImportBatch.query.get_or_404(batch_id)
    if batch.tournament_id != tournament.id:
        if is_json:
            return (
                jsonify({"success": False, "message": "Cross-tournament import unauthorized."}),
                403,
            )
        flash("Unauthorized cross-tournament operation.", "error")
        return redirect(url_for("tournament.manage_tournament", slug=slug))

    from app.services.bulk_import_service import execute_import_batch

    ok, message, imported_count = execute_import_batch(
        batch.id, current_u.id, valid_rows=valid_rows
    )

    if is_json:
        return jsonify(
            {
                "success": ok,
                "message": message,
                "imported_count": imported_count,
                "batch_id": batch.id,
            }
        ), (200 if ok else 400)

    if ok:
        flash(message, "success")
    else:
        flash(message, "error")
    return redirect(url_for("tournament.manage_tournament", slug=slug) + "#players")


@tournament_bp.route("/tournaments/<slug>/import/<int:batch_id>/errors", methods=["GET"])
@tournament_bp.route("/t/<slug>/import/<int:batch_id>/errors", methods=["GET"])
@login_required
@role_required("organizer", "admin", "superadmin")
def download_import_errors(slug, batch_id):
    """Download CSV error report for an import batch with injection protection."""
    tournament = Tournament.query.filter_by(url_slug=slug).first_or_404()
    check_tournament_ownership(tournament)

    batch = ParticipantImportBatch.query.get_or_404(batch_id)
    if batch.tournament_id != tournament.id:
        flash("Unauthorized cross-tournament access.", "error")
        return redirect(url_for("tournament.manage_tournament", slug=slug))

    from app.services.bulk_import_service import generate_error_csv_report
    from flask import Response

    error_csv = generate_error_csv_report(batch)
    return Response(
        error_csv,
        mimetype="text/csv",
        headers={"Content-Disposition": f"attachment; filename=Import_Errors_Batch_{batch.id}.csv"},
    )


@tournament_bp.route("/tournaments/<slug>/import/history", methods=["GET"])
@tournament_bp.route("/t/<slug>/import/history", methods=["GET"])
@login_required
@role_required("organizer", "admin", "superadmin")
def get_import_history(slug):
    """Retrieve import history for this tournament."""
    tournament = Tournament.query.filter_by(url_slug=slug).first_or_404()
    check_tournament_ownership(tournament)

    batches = (
        ParticipantImportBatch.query.filter_by(tournament_id=tournament.id)
        .order_by(ParticipantImportBatch.created_at.desc())
        .all()
    )

    history_data = [
        {
            "id": b.id,
            "filename": b.filename,
            "total_rows": b.total_rows,
            "valid_rows": b.valid_rows,
            "invalid_rows": b.invalid_rows,
            "duplicate_rows": b.duplicate_rows,
            "imported_rows": b.imported_rows,
            "status": b.status,
            "created_at": b.created_at.isoformat() if b.created_at else None,
            "completed_at": b.completed_at.isoformat() if b.completed_at else None,
        }
        for b in batches
    ]

    return jsonify({"success": True, "history": history_data})
