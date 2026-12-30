import json
import os
import time
from datetime import datetime, timedelta
from pathlib import Path
import requests
from pykrx import stock
import yfinance as yf

# ==========================================
# 1. 기본 설정 및 환경변수
# ==========================================
PORTFOLIO_FILE = Path(__file__).resolve().parent / "portfolio.json"

KAKAO_REST_API_KEY = os.environ.get("KAKAO_REST_API_KEY", "")
KAKAO_REFRESH_TOKEN = os.environ.get("KAKAO_REFRESH_TOKEN", "")

# 익절·손절 근접 알림 기준 (%p)
NEAR_THRESHOLD = 3.0

# 상단 브리핑 글로벌 지표
MARKET_INDICES = [
    ("나스닥", "^IXIC", ""),
    ("필라델피아 반도체", "^SOX", ""),
    ("원/달러 환율", "KRW=X", "원"),
]

# 수급·거래량 스캔용 관심 종목 (종목명: 종목코드)
WATCHLIST = {
    "삼성전기": "009150",
    "SK하이닉스": "000660",
    "HD현대일렉트릭": "267260",
    "효성중공업": "298040",
    "레인보우로보틱스": "277810",
    "한화에어로스페이스": "012450",
}

CONSECUTIVE_DAYS = 3     # 외국인·기관 연속 순매수 기준 (거래일)
VOLUME_AVG_DAYS = 20     # 평균 거래량 산출 기간 (거래일)
VOLUME_MULTIPLIER = 2.0  # 거래량 급증 기준 (평균 대비 배수)


# ==========================================
# 2. 데이터 로드 및 시세 조회 함수
# ==========================================
def load_portfolio(file_path: Path) -> list[dict]:
    """portfolio.json 파일에서 보유 종목 리스트를 읽어옵니다."""
    try:
        with file_path.open("r", encoding="utf-8") as f:
            return json.load(f)
    except FileNotFoundError:
        print(f"[오류] 포트폴리오 파일을 찾을 수 없습니다: {file_path}")
        return []
    except json.JSONDecodeError as e:
        print(f"[오류] JSON 문법 오류가 있습니다: {e}")
        return []


def get_market_summary(fallback_fx: float = 1400.0) -> tuple[list[str], float]:
    """나스닥, 필라델피아 반도체(SOX), 원/달러 환율 요약 및 환율 값을 반환합니다."""
    lines = []
    usd_krw = fallback_fx

    for label, ticker, unit in MARKET_INDICES:
        try:
            df = yf.Ticker(ticker).history(period="5d")
            if len(df) >= 2:
                curr = float(df["Close"].iloc[-1])
                prev = float(df["Close"].iloc[-2])
                chg_pct = ((curr - prev) / prev) * 100
                arrow = "🔺" if chg_pct > 0 else ("🔻" if chg_pct < 0 else "➖")

                val_str = f"{curr:,.1f}{unit}" if unit == "원" else f"{curr:,.2f}"
                lines.append(f"{arrow} {label}: {val_str} ({chg_pct:+.2f}%)")

                if ticker == "KRW=X":
                    usd_krw = curr
            elif len(df) == 1:
                curr = float(df["Close"].iloc[-1])
                val_str = f"{curr:,.1f}{unit}" if unit == "원" else f"{curr:,.2f}"
                lines.append(f"➖ {label}: {val_str}")
                if ticker == "KRW=X":
                    usd_krw = curr
            else:
                lines.append(f"- {label}: 데이터 없음")
        except Exception as e:
            print(f"[오류] {label}({ticker}) 조회 실패: {e}")
            lines.append(f"- {label}: 조회 실패")

    return lines, usd_krw


def get_latest_price(ticker: str, market: str) -> float | None:
    """국내(pykrx) 및 미국(yfinance) 종목의 최근 종가를 가져옵니다."""
    try:
        if market == "KR":
            end = datetime.now().strftime("%Y%m%d")
            start = (datetime.now() - timedelta(days=10)).strftime("%Y%m%d")
            df = stock.get_market_ohlcv_by_date(start, end, ticker)
            if df.empty:
                return None
            return float(df["종가"].iloc[-1])

        elif market == "US":
            df = yf.Ticker(ticker).history(period="5d")
            if df.empty:
                return None
            return float(df["Close"].iloc[-1])
    except Exception as e:
        print(f"[오류] {ticker} 시세 조회 실패: {e}")
        return None


# ==========================================
# 3. 관심 종목 수급·거래량 스캐너 (pykrx)
# ==========================================
def count_consecutive_net_buy(series) -> int:
    """최근 거래일부터 거슬러 올라가며 연속 순매수(> 0) 일수를 계산합니다."""
    streak = 0
    for val in reversed(series.tolist()):
        if val > 0:
            streak += 1
        else:
            break
    return streak


def check_stock_signals(name: str, ticker: str) -> list[str]:
    """단일 종목의 외국인/기관 연속 순매수 및 거래량 급증 여부를 검사합니다."""
    signals = []
    end = datetime.now().strftime("%Y%m%d")
    start = (datetime.now() - timedelta(days=50)).strftime("%Y%m%d")

    try:
        inv_df = stock.get_market_trading_value_by_date(start, end, ticker)
        if not inv_df.empty:
            foreign_col = "외국인합계" if "외국인합계" in inv_df.columns else "외국인"
            inst_col = "기관합계" if "기관합계" in inv_df.columns else "기관"

            if foreign_col in inv_df.columns:
                f_streak = count_consecutive_net_buy(inv_df[foreign_col])
                if f_streak >= CONSECUTIVE_DAYS:
                    signals.append(f"외국인 {f_streak}일 연속 순매수")

            if inst_col in inv_df.columns:
                i_streak = count_consecutive_net_buy(inv_df[inst_col])
                if i_streak >= CONSECUTIVE_DAYS:
                    signals.append(f"기관 {i_streak}일 연속 순매수")

        ohlcv_df = stock.get_market_ohlcv_by_date(start, end, ticker)
        if len(ohlcv_df) >= VOLUME_AVG_DAYS + 1:
            latest_vol = float(ohlcv_df["거래량"].iloc[-1])
            avg_vol_20 = float(ohlcv_df["거래량"].iloc[-(VOLUME_AVG_DAYS + 1):-1].mean())

            if avg_vol_20 > 0:
                vol_ratio = latest_vol / avg_vol_20
                if vol_ratio >= VOLUME_MULTIPLIER:
                    signals.append(f"거래량 급증 (20일 평균 대비 {vol_ratio:.1f}배)")

    except Exception as e:
        print(f"[오류] {name}({ticker}) 수급/거래량 조회 실패: {e}")

    return signals


def scan_watchlist(watchlist: dict[str, str]) -> str:
    """관심 종목 전체를 스캔해 특이 신호가 포착된 종목만 메시지로 정리합니다."""
    detected_lines = []

    for name, ticker in watchlist.items():
        signals = check_stock_signals(name, ticker)
        if signals:
            detected_lines.append(f"🔎 {name}({ticker})\n   └ {' / '.join(signals)}")
        time.sleep(0.3)  # KRX 요청 과부하 방지

    if not detected_lines:
        return "📡 [관심 종목 수급·거래량 스캔]\n✅ 오늘 특이 수급/거래량 신호가 포착된 종목이 없습니다."

    return "📡 [관심 종목 수급·거래량 포착]\n" + "\n".join(detected_lines)


# ==========================================
# 4. 리포트 조립 함수
# ==========================================
def build_portfolio_report(portfolio: list[dict]) -> str:
    """글로벌 시장 브리핑 + 포트폴리오 평가 + 익절/손절 알림 메시지를 생성합니다."""
    today_str = datetime.now().strftime("%Y-%m-%d")
    sections = [f"📊 [{today_str} 아침 주식 리포트]"]

    # 1) 글로벌 시장 브리핑
    market_lines, usd_krw = get_market_summary()
    sections.append("🌎 [간밤 미국장 & 환율]\n" + "\n".join(market_lines))

    if not portfolio:
        sections.append("⚠️ 보유 종목 데이터를 불러오지 못했습니다. portfolio.json을 확인해 주세요.")
        return "\n\n".join(sections)

    urgent_alerts = []
    near_alerts = []
    normal_lines = []

    total_buy_krw = 0.0
    total_eval_krw = 0.0

    for item in portfolio:
        name = item["name"]
        ticker = item["ticker"]
        market = item["market"]
        buy_price = float(item["buy_price"])
        quantity = float(item.get("quantity", 0))
        tp_pct = float(item.get("take_profit_pct", 30.0))
        sl_pct = float(item.get("stop_loss_pct", -7.0))

        curr_price = get_latest_price(ticker, market)
        if curr_price is None:
            normal_lines.append(f"- {name}: 시세 조회 실패")
            continue

        ret_pct = ((curr_price - buy_price) / buy_price) * 100
        fx = usd_krw if market == "US" else 1.0

        total_buy_krw += buy_price * quantity * fx
        eval_amt_krw = curr_price * quantity * fx
        total_eval_krw += eval_amt_krw

        unit = "원" if market == "KR" else "$"
        price_str = f"{curr_price:,.0f}{unit}" if market == "KR" else f"{unit}{curr_price:,.2f}"

        if ret_pct >= tp_pct:
            urgent_alerts.append(
                f"🎯 [익절 도달] {name} ({ret_pct:+.1f}%)\n"
                f"   현재가 {price_str} | 원칙: 50% 분할 익절 점검"
            )
        elif ret_pct <= sl_pct:
            urgent_alerts.append(
                f"🚨 [손절 도달] {name} ({ret_pct:+.1f}%)\n"
                f"   현재가 {price_str} | 기준({sl_pct:+.1f}%) 이탈"
            )
        elif ret_pct >= (tp_pct - NEAR_THRESHOLD):
            near_alerts.append(
                f"⚡ [익절 임박] {name} ({ret_pct:+.1f}%) - 목표까지 {tp_pct - ret_pct:.1f}%p"
            )
        elif ret_pct <= (sl_pct + NEAR_THRESHOLD):
            near_alerts.append(
                f"⚠️ [손절 주의] {name} ({ret_pct:+.1f}%) - 손절까지 {ret_pct - sl_pct:.1f}%p"
            )

        normal_lines.append(
            f"- {name}: {price_str} ({ret_pct:+.1f}%) | 평가 {eval_amt_krw:,.0f}원"
        )

    # 2) 전체 포트폴리오 요약
    total_profit_krw = total_eval_krw - total_buy_krw
    total_ret_pct = (total_profit_krw / total_buy_krw * 100) if total_buy_krw > 0 else 0.0

    sections.append(
        f"💰 총 평가금액: {total_eval_krw:,.0f}원\n"
        f"📈 총 평가손익: {total_profit_krw:+,.0f}원 ({total_ret_pct:+.2f}%)"
    )

    # 3) 익절·손절 알림
    if urgent_alerts:
        sections.append("🔥 [매매 원칙 도달 - 즉시 점검]\n" + "\n".join(urgent_alerts))
    if near_alerts:
        sections.append("👀 [기준선 근접 - 관심 필요]\n" + "\n".join(near_alerts))
    if not urgent_alerts and not near_alerts:
        sections.append("✅ 현재 익절/손절 기준에 도달한 종목이 없습니다.")

    # 4) 전체 보유 종목 현황
    sections.append("📋 [전체 보유 종목 현황]\n" + "\n".join(normal_lines))

    return "\n\n".join(sections)


# ==========================================
# 5. 카카오톡 '나에게 보내기' 전송 함수
# ==========================================
def get_access_token(rest_api_key: str, refresh_token: str) -> str | None:
    """Refresh Token으로 새 Access Token을 발급받습니다."""
    url = "https://kauth.kakao.com/oauth/token"
    data = {
        "grant_type": "refresh_token",
        "client_id": rest_api_key,
        "refresh_token": refresh_token,
    }
    try:
        res = requests.post(url, data=data, timeout=10)
        res.raise_for_status()
        return res.json().get("access_token")
    except Exception as e:
        print(f"[오류] 카카오 토큰 갱신 실패: {e}")
        return None


def send_kakao_message(message: str, access_token: str, link_url: str = "https://finance.naver.com") -> bool:
    """카카오톡 '나에게 보내기' API로 텍스트 메시지를 전송합니다."""
    url = "https://kapi.kakao.com/v2/api/talk/memo/default/send"
    headers = {
        "Authorization": f"Bearer {access_token}",
        "Content-Type": "application/x-www-form-urlencoded",
    }
    template = {
        "object_type": "text",
        "text": message,
        "link": {"web_url": link_url, "mobile_web_url": link_url},
        "button_title": "시세 자세히 보기",
    }
    data = {"template_object": json.dumps(template, ensure_ascii=False)}

    try:
        res = requests.post(url, headers=headers, data=data, timeout=10)
        res.raise_for_status()
        if res.json().get("result_code") == 0:
            print("✅ 카카오톡 메시지 전송 성공")
            return True
        print(f"[경고] 전송 응답 이상: {res.json()}")
        return False
    except Exception as e:
        print(f"[오류] 카카오톡 메시지 전송 실패: {e}")
        return False


# ==========================================
# 6. 메인 실행부
# ==========================================
def main():
    portfolio_data = load_portfolio(PORTFOLIO_FILE)

    # 메시지 1: 미국장 브리핑 + 포트폴리오 요약 + 익절/손절 알림
    portfolio_msg = build_portfolio_report(portfolio_data)
    print(portfolio_msg)
    print("\n" + "=" * 40 + "\n")

    # 메시지 2: 관심 종목 수급·거래량 스캔 결과 (글자 수 잘림 방지를 위해 분리 전송)
    supply_msg = scan_watchlist(WATCHLIST)
    print(supply_msg)

    # 카카오 API 키가 설정되어 있으면 실제 전송
    if KAKAO_REST_API_KEY and KAKAO_REFRESH_TOKEN:
        token = get_access_token(KAKAO_REST_API_KEY, KAKAO_REFRESH_TOKEN)
        if token:
            send_kakao_message(portfolio_msg, token)
            time.sleep(1)
            send_kakao_message(supply_msg, token)
    else:
        print("\n[안내] KAKAO_REST_API_KEY 또는 KAKAO_REFRESH_TOKEN이 없어 콘솔 출력만 수행했습니다.")


if __name__ == "__main__":
    main()

    
