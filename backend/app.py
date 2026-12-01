"""
출장경비 자동 산출 API

nginx가 /api/ 요청을 이 서비스로 리버스 프록시한다.
Naver Map / Opinet API 키는 환경변수로만 전달되며, 프런트엔드에는 절대 노출되지 않는다.
"""

from __future__ import annotations

import logging
import os
import sqlite3
from datetime import date
from urllib.parse import quote

from flask import Flask, Response, jsonify, request

import attendance
import auth
import cards
import contract
import eval_report
import evaluation
import export_utils
import game
import kpi
import payslip
import paypin
import push
import trip_rules
import usage
import withholding
from services import opinet_api
from services.calculator import (
    VOUCHER_HEADERS,
    TripCalculationResult,
    apply_return_trip,
    build_manual_route_data,
    build_trip_result,
    build_voucher_rows,
    get_allowance_reason,
    get_fuel_efficiency,
    get_vehicle_type_label,
    split_return_trip,
)
from services.naver_api import NaverMapAPIError, calculate_route_segments, get_driving_route, search_places_by_keyword
from services import rules_search
import rules_config
from app_config import get_fuel_price_label, get_fuel_price_unit, get_fuel_type_label
from hr_eval.sql.db import init_db

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)

# 운영 모드에 개발용 확인 주소가 있으면 여기서 멈춘다 — 경고가 아니라 거부 (로그인 설계 §7)
auth.refuse_unsafe_config()

app = Flask(__name__)
# 하이웍스 로그인 + 모든 /api/* 세션 검사. 세션 없이 열린 곳은 /api/health 와 로그인 받는 곳뿐 (로그인 설계 §3)
auth.register(app)
app.register_blueprint(usage.bp)  # 사용 현황 (조직도 > 사용 현황, HR만 — 위 세션 검사)
app.register_blueprint(trip_rules.bp)  # 경비 산출기 산출 기준 (연비 · 충전 단가 · 활동비 — HR 만 바꾼다)
app.register_blueprint(game.bp)  # X-ray 특공대 기록·랭킹·선물 (로그인한 사람만 — 위 세션 검사)
app.register_blueprint(kpi.bp)  # KPI 계획서 본인 쓰기 · HR 작성 기간 (로그인한 사람만 — 위 세션 검사)
app.register_blueprint(evaluation.bp)  # 인사평가: 회차 · 시작(떠 두기) · HR 명단 일 (로그인한 사람만 — 위 세션 검사)
app.register_blueprint(payslip.bp)  # 급여명세서: 잠가 저장 · 본인(공개된 달)·HR 만 (HR_PAY_KEY 가 있어야 올릴 수 있다)
app.register_blueprint(eval_report.bp)  # 평가 결과 보고용 엑셀 (HR 만 — 시작한 해는 서버가 DB 에서, 시연은 화면이 보낸 결과로 만든다)
app.register_blueprint(withholding.bp)  # 원천징수영수증: 잠가 저장 · 해 전체/사람만 · 본인(공개된 해)·HR 만 (같은 HR_PAY_KEY)
app.register_blueprint(contract.bp)  # 연봉계약서: 잠가 저장 · HR 이 올려 발송 · 직원이 서명 (같은 HR_PAY_KEY)
app.register_blueprint(paypin.bp)  # 급여·계약 비밀번호: 잠금 상태 · 정하기 · 확인 · 잠그기 · 아직 있어요 (세 앞머리 검문 gate 는 auth._guard 가 부른다)
app.register_blueprint(push.bp)  # 휴대폰 알림: 공개키 · 구독 · 구독 해제 (휴대폰 세션만 구독 — 키가 없으면 /api/push/key 가 404)
app.register_blueprint(attendance.bp)  # 근태 현황: HR PC 가 열쇠로 하루치를 올리고(세션 밖) · 팀장 · 본부장 · 대표이사 · HR 이 범위만큼 본다
app.register_blueprint(cards.bp)  # 축하 · 칭찬 카드: 보내기 · 상자 · 읽음 · 고마워요 · 숨기기 (받은 사람 · 보낸 사람만 — 글은 HR_PAY_KEY 로 잠가 저장)
# 규정 11개를 장·조·표로 나누는 데 30초쯤 걸린다(요청 제한 30초). 서버가 요청을 받기 전에 한 번 읽어 둔다 —
# gunicorn --preload라 이 결과를 작업 프로세스들이 함께 쓴다. 이후 규정 파일이 바뀌면 그 파일만 다시 읽는다(수 초).
rules_search.list_rules()

# 직원·로그인 DB (로그인 설계 §6). docker-compose.yml 이 HR_DB_PATH 를 서버 폴더 data/ 에 둔다 — 재빌드해도 남는다.
# 값이 없으면(PC 개발) 만들지 않는다. 실패해도 서버는 뜬다 — 다만 로그인·세션이 DB 를 쓰므로 /api/health 말고는 동작하지 않는다(로그 확인).
if os.environ.get("HR_DB_PATH"):
    try:
        logger.info("DB 준비 완료 (판 %s)", init_db(os.environ["HR_DB_PATH"]))
    except (sqlite3.Error, OSError):
        logger.exception("DB 준비 실패")

VEHICLE_TYPES = {"under_1800", "over_1800"}
FUEL_TYPES = {"gasoline", "diesel", "lpg", "electric"}
MAX_DESTINATIONS = 10
MAX_VOUCHER_TRIPS = 50


class ApiError(Exception):
    def __init__(self, message: str, status: int = 400):
        super().__init__(message)
        self.message = message
        self.status = status


@app.errorhandler(ApiError)
def _handle_api_error(err: ApiError):
    return jsonify({"error": err.message}), err.status


@app.errorhandler(NaverMapAPIError)
def _handle_naver_error(err: NaverMapAPIError):
    return jsonify({"error": str(err)}), 502


@app.errorhandler(404)
def _handle_not_found(_err):
    return jsonify({"error": "not found"}), 404


def _require_str(payload: dict, field: str, max_len: int = 200) -> str:
    value = payload.get(field)
    if not isinstance(value, str) or not value.strip():
        raise ApiError(f"'{field}' 값이 필요합니다.")
    value = value.strip()
    if len(value) > max_len:
        raise ApiError(f"'{field}' 값이 너무 깁니다. (최대 {max_len}자)")
    return value


def _require_destinations(payload: dict) -> list[str]:
    destinations = payload.get("destinations")
    if not isinstance(destinations, list) or not destinations:
        raise ApiError("출장지를 1곳 이상 입력해 주세요.")
    if len(destinations) > MAX_DESTINATIONS:
        raise ApiError(f"출장지는 최대 {MAX_DESTINATIONS}곳까지 입력할 수 있습니다.")
    cleaned = []
    for item in destinations:
        if not isinstance(item, str) or not item.strip():
            raise ApiError("출장지 주소가 비어 있습니다.")
        cleaned.append(item.strip())
    return cleaned


def _require_choice(payload: dict, field: str, choices: set[str]) -> str:
    value = payload.get(field)
    if value not in choices:
        raise ApiError(f"'{field}' 값이 올바르지 않습니다. ({', '.join(sorted(choices))} 중 하나)")
    return value


def _parse_trip_date(payload: dict) -> date:
    raw = payload.get("trip_date")
    if not isinstance(raw, str):
        raise ApiError("출장일자 형식이 올바르지 않습니다. (YYYY-MM-DD)")
    try:
        return date.fromisoformat(raw)
    except ValueError as exc:
        raise ApiError("출장일자 형식이 올바르지 않습니다. (YYYY-MM-DD)") from exc


def _result_to_json(result: TripCalculationResult) -> dict:
    return {
        "trip_date": result.trip_date.isoformat(),
        "departure": result.departure,
        "destinations": result.destinations,
        "vehicle_type": result.vehicle_type,
        "vehicle_type_label": get_vehicle_type_label(result.vehicle_type),
        "fuel_type": result.fuel_type,
        "fuel_type_label": get_fuel_type_label(result.fuel_type),
        "fuel_efficiency": result.fuel_efficiency,
        "fuel_price": result.fuel_price,
        "fuel_price_label": get_fuel_price_label(result.fuel_type),
        "fuel_price_unit": get_fuel_price_unit(result.fuel_type),
        "fuel_price_source": result.fuel_price_source,
        "fuel_price_is_fallback": result.fuel_price_is_fallback,
        "total_distance_km": result.total_distance_km,
        "total_duration_min": result.total_duration_min,
        "one_way_distance_km": result.one_way_distance_km,
        "fuel_used_liters": result.fuel_used_liters,
        "fuel_cost": result.fuel_cost,
        "daily_allowance": result.daily_allowance,
        "allowance_reason": get_allowance_reason(result.one_way_distance_km, result.destination_count),
        "total_payment": result.total_payment,
        "route_segments": result.route_segments,
    }


def _result_from_json(payload: dict) -> TripCalculationResult:
    """/api/calculate 응답으로 받은 JSON을 그대로 되돌려 export용 결과 객체로 되살린다."""
    try:
        return TripCalculationResult(
            trip_date=date.fromisoformat(payload["trip_date"]),
            departure=str(payload["departure"]),
            destinations=list(payload["destinations"]),
            vehicle_type=str(payload["vehicle_type"]),
            fuel_type=str(payload["fuel_type"]),
            fuel_efficiency=float(payload["fuel_efficiency"]),
            fuel_price=float(payload["fuel_price"]),
            fuel_price_source=str(payload["fuel_price_source"]),
            fuel_price_is_fallback=bool(payload["fuel_price_is_fallback"]),
            total_distance_km=float(payload["total_distance_km"]),
            total_duration_min=float(payload["total_duration_min"]),
            one_way_distance_km=float(payload["one_way_distance_km"]),
            fuel_used_liters=float(payload["fuel_used_liters"]),
            fuel_cost=int(payload["fuel_cost"]),
            daily_allowance=int(payload["daily_allowance"]),
            total_payment=int(payload["total_payment"]),
            route_segments=list(payload.get("route_segments", [])),
        )
    except (KeyError, TypeError, ValueError) as exc:
        raise ApiError("계산 결과 형식이 올바르지 않습니다. 다시 계산해 주세요.") from exc


@app.get("/api/health")
def health():
    return jsonify({"status": "ok"})


@app.post("/api/search-places")
def search_places():
    payload = request.get_json(silent=True) or {}
    query = _require_str(payload, "query", max_len=100)
    results = search_places_by_keyword(query)
    return jsonify({"results": results})


@app.post("/api/calculate")
def calculate():
    """
    거리 직접 입력 모드에서는 출발지/출장지 주소가 필요 없다.
    (원본 앱과 동일하게 출발지="거리 직접 입력", 출장지=["출장지 1", ...]로 자동 채운다)
    주소 모드에서 return_trip이 참이면 마지막 출장지 -> 출발지 복귀 구간을 더한다(출장지 수에는 세지 않음).
    """
    payload = request.get_json(silent=True) or {}

    trip_date = _parse_trip_date(payload)
    vehicle_type = _require_choice(payload, "vehicle_type", VEHICLE_TYPES)
    fuel_type = _require_choice(payload, "fuel_type", FUEL_TYPES)
    manual = payload.get("manual_distance")

    if manual:
        if not isinstance(manual, dict) or "total_km" not in manual:
            raise ApiError("거리 직접 입력 값이 올바르지 않습니다.")
        try:
            total_km = float(manual["total_km"])
            dest_count = int(manual.get("destination_count", 1))
        except (TypeError, ValueError) as exc:
            raise ApiError("총 이동거리/출장지 개수는 숫자로 입력해 주세요.") from exc
        if total_km <= 0:
            raise ApiError("총 이동거리를 입력해 주세요.")
        if dest_count < 1 or dest_count > MAX_DESTINATIONS:
            raise ApiError(f"출장지 개수는 1~{MAX_DESTINATIONS} 사이여야 합니다.")

        departure = "거리 직접 입력"
        destinations = [f"출장지 {i + 1}" for i in range(dest_count)]
        route_data = build_manual_route_data(total_km)
    else:
        departure = _require_str(payload, "departure")
        destinations, return_trip = split_return_trip(departure, _require_destinations(payload), bool(payload.get("return_trip")))
        route_data = calculate_route_segments([departure, *destinations, *([departure] if return_trip else [])])
        if return_trip:
            apply_return_trip(route_data)
        elif len(destinations) == 2:
            # 복귀 없는 2곳 출장: 두 번째 출장지가 회사에서 얼마나 먼지는 구간 거리로 알 수 없어 따로 잰다
            direct_km = get_driving_route(departure, destinations[1])["distance_km"]
            route_data["one_way_distance_km"] = max(route_data["one_way_distance_km"], direct_km)

    rules = trip_rules.for_day(trip_date)  # 출장일자에 맞는 산출 기준 (HR 이 적용 시작일과 함께 바꾼다)
    fuel_price_info = opinet_api.get_gyeonggi_previous_month_avg_price(trip_date, fuel_type, rules["charge_price"])
    result = build_trip_result(trip_date, departure, destinations, vehicle_type, fuel_type, route_data, fuel_price_info, rules)

    return jsonify(_result_to_json(result))


def _send_file(data: bytes, filename: str, mimetype: str) -> Response:
    """한글 파일명은 HTTP 헤더에 그대로 못 넣으므로 RFC 5987 형식으로 인코딩한다."""
    response = Response(data, mimetype=mimetype)
    response.headers["Content-Disposition"] = f"attachment; filename=download; filename*=UTF-8''{quote(filename)}"
    return response


@app.post("/api/export/excel")
def export_excel():
    payload = request.get_json(silent=True) or {}
    result = _result_from_json(payload)
    data = export_utils.export_to_excel(result)
    filename = f"출장경비_{result.trip_date.isoformat()}.xlsx"
    return _send_file(data, filename, "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")


@app.post("/api/export/pdf")
def export_pdf():
    payload = request.get_json(silent=True) or {}
    result = _result_from_json(payload)
    data = export_utils.export_to_pdf(result)
    filename = f"출장경비_{result.trip_date.isoformat()}.pdf"
    return _send_file(data, filename, "application/pdf")


@app.post("/api/export/application-form")
def export_application_form():
    payload = request.get_json(silent=True) or {}
    result = _result_from_json(payload)
    applicant_name = payload.get("applicant_name") or ""
    if not isinstance(applicant_name, str):
        applicant_name = ""
    data = export_utils.export_application_form(result, applicant_name.strip()[:50])
    filename = f"출장신청서_{result.trip_date.isoformat()}.pdf"
    return _send_file(data, filename, "application/pdf")


def _voucher_rows(payload: dict) -> list[list]:
    """화면이 보낸 전표 목록(신청자·귀속부서·출장들)을 확인하고 전표 줄로 바꾼다."""
    applicant = _require_str(payload, "applicant", max_len=50)
    team = _require_str(payload, "team", max_len=50)
    trips = payload.get("trips")
    if not isinstance(trips, list) or not trips:
        raise ApiError("전표에 담은 출장이 없습니다.")
    if len(trips) > MAX_VOUCHER_TRIPS:
        raise ApiError(f"전표에는 한 번에 {MAX_VOUCHER_TRIPS}건까지 담을 수 있습니다.")

    cleaned = []
    for trip in trips:
        try:
            item = {
                "region": _require_str(trip, "region", max_len=50),
                "count": int(trip["count"]),
                "km": float(trip["km"]),
                "fuel_cost": int(trip["fuel_cost"]),
                "allowance": int(trip["allowance"]),
            }
        except (AttributeError, KeyError, TypeError, ValueError) as exc:
            raise ApiError("전표 항목 형식이 올바르지 않습니다. 다시 담아 주세요.") from exc
        if item["count"] < 1 or not item["km"] > 0 or item["fuel_cost"] < 0 or item["allowance"] < 0:
            raise ApiError("전표 항목 값이 올바르지 않습니다. 다시 담아 주세요.")
        cleaned.append(item)
    try:
        return build_voucher_rows(applicant, team, cleaned)
    except ValueError as exc:  # 계정과목을 모르는 제조팀
        raise ApiError(str(exc)) from exc


@app.post("/api/voucher")
def voucher_rows():
    """전표 줄을 그대로 돌려준다 (화면의 '표 복사'용)."""
    payload = request.get_json(silent=True) or {}
    return jsonify({"headers": VOUCHER_HEADERS, "rows": _voucher_rows(payload)})


@app.post("/api/export/voucher")
def export_voucher():
    payload = request.get_json(silent=True) or {}
    data = export_utils.export_voucher(_voucher_rows(payload))
    return _send_file(data, "출장경비_회계전표.xlsx", "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")


RULE_FILE_MIMETYPES = {
    ".pdf": "application/pdf",
    ".docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
}


@app.get("/api/rules/search")
def rules_search_route():
    query = request.args.get("q", "")
    if not query.strip():
        raise ApiError("검색어를 입력해 주세요.")
    if len(query) > 100:
        raise ApiError("검색어가 너무 깁니다.")
    return jsonify(rules_search.search(query))


@app.get("/api/rules")
def rules_list_route():
    return jsonify({"rules": rules_search.list_rules()})


@app.get("/api/rules/faq")
def rules_faq_route():
    rules = trip_rules.for_day(auth._today())  # 글 속 {연비1800미만} 같은 자리를 오늘 산출 기준으로 채운다
    return jsonify({"answers": {k: trip_rules.fill(v, rules) for k, v in rules_search.faq_answers().items()}})


@app.get("/api/rules/<rule_id>")
def rules_doc_route(rule_id: str):
    rule = rules_config.get_rule(rule_id)
    if not rule:
        raise ApiError("존재하지 않는 규정입니다.", status=404)
    doc = rules_search.get_doc(rule)
    if not doc:
        raise ApiError("아직 서버에 등록되지 않은 규정 파일입니다. 담당자에게 문의해 주세요.", status=404)
    return jsonify({"id": rule["id"], "title": rule["title"], **doc})


@app.get("/api/rules/<rule_id>/file")
def rules_file_route(rule_id: str):
    rule = rules_config.get_rule(rule_id)
    if not rule:
        raise ApiError("존재하지 않는 규정입니다.", status=404)

    path = rules_config.rule_file_path(rule)
    if not os.path.isfile(path):
        raise ApiError("아직 서버에 등록되지 않은 규정 파일입니다. 담당자에게 문의해 주세요.", status=404)

    ext = os.path.splitext(path)[1].lower()
    mimetype = RULE_FILE_MIMETYPES.get(ext, "application/octet-stream")
    disposition = "inline" if ext == ".pdf" else "attachment"

    with open(path, "rb") as f:
        data = f.read()

    response = Response(data, mimetype=mimetype)
    response.headers["Content-Disposition"] = f"{disposition}; filename*=UTF-8''{quote(rule['filename'])}"
    return response


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=8000)
