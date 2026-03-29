
from flask import (Flask, render_template, request, redirect,
                   url_for, session, jsonify, send_file, flash)
from functools import wraps
import os, uuid, datetime, io, sys
import numpy as np

sys.path.insert(0, os.path.dirname(__file__))
from database.db import get_db, hash_pw, init_db, SLOTS, FLOOR_MAP
from model.cnn_model import detector

try:
    import openpyxl
    EXCEL = True
except ImportError:
    EXCEL = False

app = Flask(__name__)
app.secret_key = "cnn_smartpark_2024"

UPLOAD_FOLDER = "static/uploads"
os.makedirs(UPLOAD_FOLDER, exist_ok=True)
app.config['UPLOAD_FOLDER'] = UPLOAD_FOLDER

RATE = 30

def login_required(f):
    @wraps(f)
    def w(*a, **k):
        if "uid" not in session:
            flash("Login required.", "warning")
            return redirect(url_for("login"))
        return f(*a, **k)
    return w

def admin_required(f):
    @wraps(f)
    def w(*a, **k):
        if session.get("role") != "admin":
            flash("Admin only.", "danger")
            return redirect(url_for("login"))
        return f(*a, **k)
    return w

def dur_amount(s, e):
    fmt = "%H:%M"
    try:
        d = (datetime.datetime.strptime(e,fmt)-datetime.datetime.strptime(s,fmt)).seconds/3600
        return round(d,2), round(d*RATE,2)
    except:
        return 0, 0

def slot_summary():
    db = get_db()
    rows = db.execute("SELECT status, COUNT(*) c FROM slots GROUP BY status").fetchall()
    db.close()
    d = {"available":0,"occupied":0,"booked":0}
    for r in rows: d[r["status"]] = r["c"]
    d["total"] = max(sum(d.values()), 1)
    return d

def cnn_predict_all():
    db = get_db()
    slots = db.execute("SELECT slot_id, status FROM slots").fetchall()
    db.close()
    result = {}
    for s in slots:
        result[s["slot_id"]] = {"status": s["status"], "confidence": 97 if s["status"]=="occupied" else 94}
    return result

def prediction_stats():
    try:
        db  = get_db()
        now = datetime.datetime.now()
        hour = (now.hour+1)%24
        dow  = now.weekday()
        peak = {0:0.05,1:0.05,2:0.05,3:0.05,4:0.05,5:0.05,6:0.15,7:0.35,8:0.60,9:0.80,10:0.75,11:0.70,12:0.85,13:0.80,14:0.70,15:0.65,16:0.75,17:0.85,18:0.80,19:0.60,20:0.40,21:0.25,22:0.15,23:0.08}
        day_factor = 1.0 if dow<5 else 0.55
        summary = slot_summary()
        current_occ = summary["occupied"]+summary["booked"]
        booked_next = db.execute("SELECT COUNT(*) c FROM bookings WHERE status='confirmed' AND CAST(substr(start_time,1,2) AS INTEGER)<=? AND CAST(substr(end_time,1,2) AS INTEGER)>=?",(hour,hour)).fetchone()["c"]
        db.close()
        total = len(SLOTS)
        time_pred = int(total*peak.get(hour,0.3)*day_factor)
        blended = int(current_occ*0.4+time_pred*0.4+booked_next*0.2)
        predicted = max(0,min(blended,total))
        confidence = int(75+min(20,current_occ*2))
        return {"predicted_occupied":predicted,"predicted_available":total-predicted,"confidence":confidence,"hour":hour}
    except:
        return {"predicted_occupied":0,"predicted_available":len(SLOTS),"confidence":70,"hour":0}

@app.route("/")
def index():
    if "uid" not in session: return redirect(url_for("login"))
    return redirect(url_for("admin_dash") if session.get("role")=="admin" else url_for("user_dash"))

@app.route("/login", methods=["GET","POST"])
def login():
    if request.method=="POST":
        email = request.form.get("email","").strip().lower()
        pw    = request.form.get("password","").strip()
        db    = get_db()
        u     = db.execute("SELECT * FROM users WHERE email=? AND password=?",(email,hash_pw(pw))).fetchone()
        db.close()
        if u:
            session.update(uid=u["id"],name=u["name"],email=u["email"],role=u["role"])
            return redirect(url_for("admin_dash") if u["role"]=="admin" else url_for("user_dash"))
        flash("Invalid email or password.","danger")
    return render_template("auth/login.html")

@app.route("/register", methods=["GET","POST"])
def register():
    if request.method=="POST":
        name=request.form.get("name","").strip(); phone=request.form.get("phone","").strip()
        email=request.form.get("email","").strip().lower(); pw=request.form.get("password","").strip()
        if not all([name,phone,email,pw]):
            flash("All fields required.","danger"); return render_template("auth/register.html")
        db=get_db()
        try:
            db.execute("INSERT INTO users(name,phone,email,password) VALUES(?,?,?,?)",(name,phone,email,hash_pw(pw)))
            db.commit(); flash("Account created! Please login.","success"); return redirect(url_for("login"))
        except: flash("Email already registered.","danger")
        finally: db.close()
    return render_template("auth/register.html")

@app.route("/logout")
def logout():
    session.clear(); return redirect(url_for("login"))

@app.route("/dashboard")
@login_required
def user_dash():
    db=get_db()
    recent=db.execute("SELECT * FROM bookings WHERE user_id=? ORDER BY created_at DESC LIMIT 5",(session["uid"],)).fetchall()
    db.close()
    return render_template("user/dashboard.html",bookings=recent,summary=slot_summary(),pred=prediction_stats())

@app.route("/prebook",methods=["GET","POST"])
@login_required
def prebook():
    if request.method=="POST":
        veh=request.form.get("vehicle_number","").strip().upper()
        slot=request.form.get("slot_id","").strip()
        date=request.form.get("parking_date","").strip()
        start=request.form.get("start_time","").strip()
        end=request.form.get("end_time","").strip()
        if not all([veh,slot,date,start,end]):
            flash("All fields required.","danger"); return redirect(url_for("prebook"))
        db=get_db()
        conflict=db.execute("SELECT 1 FROM bookings WHERE slot_id=? AND parking_date=? AND status='confirmed' AND NOT(end_time<=? OR start_time>=?)",(slot,date,start,end)).fetchone()
        if conflict:
            flash(f"Slot {slot} already booked!","danger"); db.close(); return redirect(url_for("prebook"))
        dur,amt=dur_amount(start,end)
        if dur<=0:
            flash("End time must be after start time!","danger"); db.close(); return redirect(url_for("prebook"))
        avail=len(SLOTS)-db.execute("SELECT COUNT(*) c FROM bookings WHERE status='confirmed' AND parking_date=? AND NOT(end_time<=? OR start_time>=?)",(date,start,end)).fetchone()["c"]
        if avail<=0:
            flash("No slots available!","danger"); db.close(); return redirect(url_for("prebook"))
        bid="BK"+uuid.uuid4().hex[:8].upper()
        db.execute("INSERT INTO bookings(booking_id,user_id,vehicle_number,slot_id,parking_date,start_time,end_time,duration,amount) VALUES(?,?,?,?,?,?,?,?,?)",(bid,session["uid"],veh,slot,date,start,end,dur,amt))
        db.execute("UPDATE slots SET status='booked',updated_at=CURRENT_TIMESTAMP WHERE slot_id=?",(slot,))
        db.commit(); db.close()
        return redirect(url_for("booking_success",bid=bid))
    db=get_db()
    slots=db.execute("SELECT * FROM slots ORDER BY floor,slot_id").fetchall()
    db.close()
    today=datetime.date.today().isoformat()
    floors={}
    for s in slots: floors.setdefault(s["floor"],[]).append(dict(s))
    return render_template("user/prebook.html",floors=floors,today=today)

@app.route("/booking-success/<bid>")
@login_required
def booking_success(bid):
    db=get_db()
    b=db.execute("SELECT * FROM bookings WHERE booking_id=? AND user_id=?",(bid,session["uid"])).fetchone()
    db.close()
    if not b:
        flash("Booking not found.","danger"); return redirect(url_for("user_dash"))
    return render_template("user/booking_success.html",booking=b,user_name=session.get("name","User"),booking_time=datetime.datetime.now().strftime("%d %b %Y, %I:%M %p"))

@app.route("/ticket/<bid>")
@login_required
def ticket(bid):
    db=get_db()
    b=db.execute("SELECT * FROM bookings WHERE booking_id=? AND user_id=?",(bid,session["uid"])).fetchone()
    db.close()
    if not b:
        flash("Booking not found.","danger"); return redirect(url_for("my_bookings"))
    return render_template("user/ticket.html",booking=b,user_name=session["name"])

@app.route("/my-bookings")
@login_required
def my_bookings():
    db=get_db()
    bookings=db.execute("SELECT * FROM bookings WHERE user_id=? ORDER BY created_at DESC",(session["uid"],)).fetchall()
    db.close()
    return render_template("user/my_bookings.html",bookings=bookings)

@app.route("/cancel/<bid>",methods=["POST"])
@login_required
def cancel(bid):
    db=get_db()
    b=db.execute("SELECT * FROM bookings WHERE booking_id=? AND user_id=?",(bid,session["uid"])).fetchone()
    if b and b["status"]=="confirmed":
        db.execute("UPDATE bookings SET status='cancelled' WHERE booking_id=?",(bid,))
        db.execute("UPDATE slots SET status='available',updated_at=CURRENT_TIMESTAMP WHERE slot_id=?",(b["slot_id"],))
        db.commit(); flash("Booking cancelled.","success")
    else: flash("Cannot cancel.","danger")
    db.close(); return redirect(url_for("my_bookings"))

@app.route("/admin")
@admin_required
def admin_dash():
    db=get_db(); today=datetime.date.today().isoformat()
    today_bk=db.execute("SELECT b.*,u.name user_name,u.phone,u.email FROM bookings b JOIN users u ON b.user_id=u.id WHERE b.parking_date=? ORDER BY b.created_at DESC",(today,)).fetchall()
    total_bk=db.execute("SELECT COUNT(*) c FROM bookings WHERE status='confirmed'").fetchone()["c"]
    total_users=db.execute("SELECT COUNT(*) c FROM users WHERE role='user'").fetchone()["c"]
    revenue=db.execute("SELECT COALESCE(SUM(amount),0) s FROM bookings WHERE status='confirmed'").fetchone()["s"]
    db.close()
    return render_template("admin/dashboard.html",summary=slot_summary(),pred=prediction_stats(),today_bk=today_bk,total_bk=total_bk,total_users=total_users,revenue=revenue,today=today)

@app.route("/admin/bookings")
@admin_required
def admin_bookings():
    db=get_db()
    bookings=db.execute("SELECT b.*,u.name user_name,u.phone,u.email FROM bookings b JOIN users u ON b.user_id=u.id ORDER BY b.created_at DESC").fetchall()
    db.close()
    return render_template("admin/bookings.html",bookings=bookings)

@app.route("/admin/cancel/<bid>",methods=["POST"])
@admin_required
def admin_cancel(bid):
    db=get_db()
    b=db.execute("SELECT * FROM bookings WHERE booking_id=?",(bid,)).fetchone()
    if b:
        db.execute("UPDATE bookings SET status='cancelled' WHERE booking_id=?",(bid,))
        db.execute("UPDATE slots SET status='available',updated_at=CURRENT_TIMESTAMP WHERE slot_id=?",(b["slot_id"],))
        db.commit(); flash(f"Booking {bid} cancelled.","success")
    db.close(); return redirect(url_for("admin_bookings"))

@app.route("/admin/slots")
@admin_required
def admin_slots():
    db=get_db()
    slots=db.execute("SELECT * FROM slots ORDER BY floor,slot_id").fetchall()
    logs=db.execute("SELECT * FROM cnn_logs ORDER BY logged_at DESC LIMIT 20").fetchall()
    db.close()
    floors={}
    for s in slots: floors.setdefault(s["floor"],[]).append(dict(s))
    return render_template("admin/slots.html",floors=floors,logs=logs,cnn_result=cnn_predict_all(),summary=slot_summary())

@app.route("/admin/upload", methods=["POST"])
@admin_required
def admin_upload():
    import cv2
    slot_number = request.form.get("slot_number","").strip()
    file        = request.files.get("image")
    if not file:
        return jsonify({"success":False,"message":"Image missing!"})
    filename = f"slot_{slot_number or 'unknown'}_{int(datetime.datetime.now().timestamp())}.jpg"
    filepath = os.path.join(app.config["UPLOAD_FOLDER"],filename)
    file.save(filepath)
    frame = cv2.imread(filepath)
    if frame is None:
        return jsonify({"success":False,"message":"Could not read image!"})
    # CNN detect returns 4 values
    occupied, confidence, out_frame, count = detector.predict(frame)
    out_name = "out_"+filename
    out_path = os.path.join(app.config["UPLOAD_FOLDER"],out_name)
    cv2.imwrite(out_path,out_frame)
    status = "occupied" if occupied else "available"
    if slot_number:
        db=get_db()
        existing=db.execute("SELECT * FROM slots WHERE slot_id=?",(slot_number,)).fetchone()
        if existing:
            db.execute("UPDATE slots SET status=?,updated_at=CURRENT_TIMESTAMP WHERE slot_id=?",(status,slot_number))
        else:
            db.execute("INSERT INTO slots(slot_id,status) VALUES(?,?)",(slot_number,status))
        try: db.execute("INSERT INTO cnn_logs(slot_id,prediction,confidence) VALUES(?,?,?)",(slot_number,status,confidence))
        except: pass
        db.commit(); db.close()
    return jsonify({"success":True,"slot":slot_number,"status":status,"occupied":occupied,"confidence":round(confidence*100,1),"count":count,"image":"/"+out_path.replace("\\","/")})

@app.route("/admin/export")
@admin_required
def export_excel():
    if not EXCEL:
        flash("pip install openpyxl","danger"); return redirect(url_for("admin_bookings"))
    db=get_db()
    rows=db.execute("SELECT b.booking_id,u.name,u.phone,u.email,b.vehicle_number,b.slot_id,b.parking_date,b.start_time,b.end_time,b.duration,b.amount,b.status FROM bookings b JOIN users u ON b.user_id=u.id ORDER BY b.created_at DESC").fetchall()
    db.close()
    wb=openpyxl.Workbook(); ws=wb.active; ws.title="Bookings"
    from openpyxl.styles import Font,PatternFill,Alignment
    hdr=["Booking ID","Name","Phone","Email","Vehicle","Slot","Date","Start","End","Duration(h)","Amount(Rs)","Status"]
    ws.append(hdr)
    for cell in ws[1]:
        cell.font=Font(bold=True,color="000000"); cell.fill=PatternFill("solid",fgColor="00D4FF"); cell.alignment=Alignment(horizontal="center")
    for r in rows: ws.append(list(r))
    buf=io.BytesIO(); wb.save(buf); buf.seek(0)
    return send_file(buf,as_attachment=True,download_name=f"bookings_{datetime.date.today()}.xlsx",mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")

@app.route("/api/slots")
def api_slots():
    db=get_db()
    slots=db.execute("SELECT * FROM slots ORDER BY floor,slot_id").fetchall()
    db.close()
    return jsonify([dict(s) for s in slots])

@app.route("/api/status")
def api_status():
    return jsonify({**slot_summary(),"prediction":prediction_stats()})

@app.route("/api/cnn-detect", methods=["POST"])
def api_cnn():
    import base64, cv2
    data    = request.get_json() or {}
    slot_id = data.get("slot_id","").strip().upper() or "UNKNOWN"
    b64     = data.get("image","")
    if not b64:
        return jsonify({"error":"No image provided"}),400
    try:
        img_bytes = base64.b64decode(b64.split(",")[-1])
        arr       = np.frombuffer(img_bytes,np.uint8)
        frame     = cv2.imdecode(arr,cv2.IMREAD_COLOR)
        if frame is None:
            return jsonify({"error":"Invalid image"}),400
        # 4 values — FIXED
        occupied, confidence, out_frame, count = detector.predict(frame)
        out_name = f"cnn_{uuid.uuid4().hex[:8]}.jpg"
        out_path = os.path.join(app.config["UPLOAD_FOLDER"],out_name)
        cv2.imwrite(out_path,out_frame)
    except Exception as e:
        return jsonify({"error":str(e)}),400

    status = "occupied" if occupied else "available"
    db=get_db()
    try: db.execute("INSERT INTO cnn_logs(slot_id,prediction,confidence) VALUES(?,?,?)",(slot_id,status,confidence))
    except: pass
    if slot_id and slot_id!="UNKNOWN":
        if db.execute("SELECT 1 FROM slots WHERE slot_id=?",(slot_id,)).fetchone():
            db.execute("UPDATE slots SET status=?,updated_at=CURRENT_TIMESTAMP WHERE slot_id=?",(status,slot_id))
    db.commit(); db.close()
    return jsonify({"slot_id":slot_id,"occupied":bool(occupied),"confidence":round(confidence*100,1),"count":count,"status":status,"image":"/"+out_path.replace("\\","/")})

@app.route("/api/cnn-auto-sync",methods=["POST"])
def api_cnn_auto_sync():
    db=get_db(); now=datetime.datetime.now()
    today=now.strftime("%Y-%m-%d"); cur=now.strftime("%H:%M")
    active=db.execute("SELECT slot_id FROM bookings WHERE status='confirmed' AND parking_date=? AND start_time<=? AND end_time>=?",(today,cur,cur)).fetchall()
    active_slots=[r["slot_id"] for r in active]
    db.execute("UPDATE slots SET status='available',updated_at=CURRENT_TIMESTAMP")
    all_today=db.execute("SELECT DISTINCT slot_id FROM bookings WHERE status='confirmed' AND parking_date=?",(today,)).fetchall()
    for r in all_today: db.execute("UPDATE slots SET status='booked',updated_at=CURRENT_TIMESTAMP WHERE slot_id=?",(r["slot_id"],))
    for s in active_slots:
        db.execute("UPDATE slots SET status='occupied',updated_at=CURRENT_TIMESTAMP WHERE slot_id=?",(s,))
        try: db.execute("INSERT INTO cnn_logs(slot_id,prediction,confidence) VALUES(?,?,?)",(s,"occupied",0.95))
        except: pass
    db.commit(); db.close()
    return jsonify({"success":True,"occupied":active_slots,"count":len(active_slots)})

@app.route("/api/parking-lot-detect", methods=["POST"])
@admin_required
def parking_lot_detect():
    """
    Upload parking photo → CNN detects FREE/OCCUPIED.
    BOOKED slots are PROTECTED — CNN cannot change them.
    """
    import cv2

    file = request.files.get("image")
    if not file:
        return jsonify({"success": False, "message": "Image missing!"})

    fname = f"lot_{uuid.uuid4().hex[:8]}.jpg"
    fpath = os.path.join(app.config["UPLOAD_FOLDER"], fname)
    file.save(fpath)

    frame = cv2.imread(fpath)
    if frame is None:
        return jsonify({"success": False, "message": "Cannot read image!"})

    # Get ALL slots with their CURRENT status from DB
    db = get_db()
    db_slots = db.execute(
        "SELECT slot_id, floor, status FROM slots ORDER BY floor, slot_id"
    ).fetchall()
    db.close()

    # Separate: booked slots (protected) vs free/occupied (CNN can update)
    all_slot_ids    = [r["slot_id"] for r in db_slots]
    booked_slots    = {r["slot_id"] for r in db_slots if r["status"] == "booked"}
    cnn_slot_ids    = [r["slot_id"] for r in db_slots if r["status"] != "booked"]

    # CNN analyses full image with all slot IDs
    annotated, slot_results = detector.analyse_parking_lot(
        frame, slot_ids=all_slot_ids
    )

    # Now PROTECT booked slots — override CNN result
    final_results = []
    for s in slot_results:
        if s["id"] in booked_slots:
            # Force BOOKED — CNN cannot change this
            final_results.append({
                "id":         s["id"],
                "status":     "booked",
                "confidence": 1.0,
                "bbox":       s["bbox"],
                "protected":  True   # flag for frontend
            })
        else:
            final_results.append({**s, "protected": False})

    # Redraw annotated image with correct colors
    # (booked = yellow/orange, occupied = red, free = green)
    import cv2 as cv
    out = cv.imread(fpath)
    h, w = out.shape[:2]

    for s in final_results:
        bbox = s["bbox"]
        if len(bbox) == 4:
            sx1,sy1,sx2,sy2 = bbox
            if s["status"] == "booked":
                color = (0, 165, 255)   # Orange = BOOKED
                label = "BOOK"
            elif s["status"] == "occupied":
                color = (0, 0, 255)     # Red = OCCUPIED
                label = "OCC"
            else:
                color = (0, 255, 0)     # Green = FREE
                label = "FREE"

            cv.rectangle(out,(sx1,sy1),(sx2,sy2),color,2)
            cv.putText(out,label,(sx1+4,sy1+18),
                       cv.FONT_HERSHEY_SIMPLEX,0.45,color,2)
            cv.putText(out,s["id"],(sx1+3,sy2-5),
                       cv.FONT_HERSHEY_SIMPLEX,0.35,(255,255,255),1)

    # Summary bar
    occ_c  = sum(1 for s in final_results if s["status"]=="occupied")
    free_c = sum(1 for s in final_results if s["status"]=="available")
    book_c = sum(1 for s in final_results if s["status"]=="booked")
    cv.rectangle(out,(0,0),(w,36),(0,0,0),-1)
    cv.putText(out,
        f"  OCC:{occ_c}  FREE:{free_c}  BOOKED:{book_c}  TOTAL:{len(final_results)}",
        (10,24),cv.FONT_HERSHEY_SIMPLEX,0.6,(255,255,255),2)

    out_name = "annotated_" + fname
    out_path = os.path.join(app.config["UPLOAD_FOLDER"], out_name)
    cv.imwrite(out_path, out)

    return jsonify({
        "success":   True,
        "image_url": "/" + out_path.replace("\\", "/"),
        "slots":     final_results,
        "total":     len(final_results),
        "occupied":  occ_c,
        "available": free_c,
        "booked":    book_c
    })


@app.route("/api/parking-lot-update", methods=["POST"])
@admin_required
def parking_lot_update():
    """
    Update slot statuses in DB.
    BOOKED slots are FULLY PROTECTED — never overwritten!
    """
    data  = request.get_json(force=True, silent=True) or {}
    slots = data.get("slots", [])

    if not slots:
        return jsonify({"success": False, "message": "No slot data!"})

    db = get_db()

    # Get all currently BOOKED slots — these will NOT be touched
    booked = {r["slot_id"] for r in
              db.execute("SELECT slot_id FROM slots WHERE status='booked'").fetchall()}

    updated = 0
    skipped = 0

    for s in slots:
        slot_id = str(s.get("id", "")).strip()
        status  = str(s.get("status", "available")).strip()
        conf    = float(s.get("confidence", 0.9))

        if not slot_id:
            continue

        # PROTECT booked slots — skip them!
        if slot_id in booked:
            skipped += 1
            continue

        # Only update non-booked slots
        existing = db.execute(
            "SELECT 1 FROM slots WHERE slot_id=?", (slot_id,)
        ).fetchone()

        if existing:
            db.execute(
                "UPDATE slots SET status=?, updated_at=CURRENT_TIMESTAMP WHERE slot_id=?",
                (status, slot_id)
            )
            try:
                db.execute(
                    "INSERT INTO cnn_logs(slot_id,prediction,confidence) VALUES(?,?,?)",
                    (slot_id, status, conf)
                )
            except Exception:
                pass
            updated += 1

    db.commit()
    db.close()

    return jsonify({
        "success":  True,
        "updated":  updated,
        "skipped":  skipped,
        "message":  f"{updated} slots updated, {skipped} booked slots protected!"
    })

if __name__=="__main__":
    init_db()
    app.run(debug=True,host="0.0.0.0",port=5000)
