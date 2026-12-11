# Báo cáo Day 25: SRE cho dịch vụ LLM

Họ tên: Bùi Ngọc Hùng · MSSV: 2A202603770 · Máy đo: 12th Gen Intel Core i5-12450H, 12 luồng logic (`os.cpu_count()`), Windows 11 Home 10.0.26200, Python 3.13.15 (`meta.python` trong mọi `results/*.json`), seed 25.

Mọi số liệu dẫn kèm đường dẫn tệp trong `results/`. Quy ước thư mục:

- `results/before/`: toàn bộ `lab.py all --out results/before` chạy với **policy starter** (mốc "trước").
- `results/`: `lab.py all` với **policy cuối** (`submission/policy.py`, `submission/alerts.json`).
- `results/steps/<bước>/`: các lượt đối chứng, sinh bằng `lab.py <lệnh> --policy <bản biến thể> --out results/steps/<bước>`. Mỗi biến thể = `submission/policy.py` cuối + vài dòng ghi đè ở cuối tệp (ghi rõ ở từng mục), nên ai cũng tái tạo được.

## Phần A: SLI, SLO và baseline

**A1.** SLI đã chọn và lý do tách TTFT/TPOT.

| SLI | Định nghĩa (đo tại gateway) | SLO (`submission/slo.json`, giữ nguyên) |
|---|---|---|
| Availability | số request `status == 200` / tổng request hợp lệ (trường `status` trong `*.requests.jsonl`) | ≥ 99% trong 30 ngày |
| Latency | tỉ lệ request thành công có `ttft_ms` ≤ 800 ms, TTFT tính từ lúc gateway nhận request đến token đầu, nên **gồm cả xếp hàng, retry và backoff** | ≥ 95% (tức TTFT p95 ≤ 800 ms) |
| TPOT (theo dõi, không ký SLO) | `tpot_ms` = (t token cuối − t token đầu)/(n−1) | chỉ dashboard |

`good_rate` trong `results/*.json` chính là hợp của hai SLI (thành công **và** TTFT ≤ 800 ms), dùng làm "goodput".

Không gộp TTFT với TPOT thành một "latency" vì hai số do hai cơ chế khác nhau gây ra và đi theo hai hướng khác nhau:
- TTFT do **hàng đợi + prefill + retry** quyết định, tức là vấn đề capacity/độ tin cậy của gateway. TPOT do **tốc độ decode của model** quyết định. Bằng chứng: ở `results/before/fairness.json`, shop có TTFT p50 = 6050,2 ms (hàng đợi do `noisy` chiếm slot) nhưng TPOT p50 vẫn 8,69 ms, y như baseline (`results/before/baseline.json`: 8,75 ms). Một số latency tổng sẽ không chỉ ra được rằng lỗi nằm ở hàng đợi.
- Khi chuyển sang fallback, TPOT đổi theo model: `results/chaos.json` → `outage` (100% fallback-small) TPOT p50 = 5,23 ms so với 8,83 ms của main-large ở `results/baseline.json`.
- Tổng thời gian = TTFT + (n−1)·TPOT tỉ lệ với độ dài câu trả lời (`max_tokens`): câu trả lời dài sẽ "vi phạm" dù hệ thống khoẻ. Với chat streaming, người dùng cảm nhận độ trễ chủ yếu qua TTFT, nên SLO đặt lên TTFT.

**A2.** p95 TTFT tự tính và so với `results/baseline.json`.

```python
import json
rs = [json.loads(l) for l in open("results/baseline.requests.jsonl", encoding="utf-8")]
t = sorted(r["ttft_ms"] for r in rs if r["status"] == 200)
print(len(rs), len(t), t[int(0.95 * len(t))])   # 137 137 188.1
```

137 request, cả 137 có `status` 200; p95 nearest-rank (phần tử thứ `int(0,95·137) = 130` sau khi sắp xếp) = **188,1 ms**, **khớp đúng** `ttft_ms.p95 = 188.1` trong `results/baseline.json` (p50 127,5, p99 276,1). Khớp tuyệt đối vì cùng phương pháp với `pct()` của gateway (`s[min(n−1, int(q·n))]`) và cùng tập mẫu (chỉ request thành công). Nếu dùng nội suy (`statistics.quantiles(..., method="inclusive")`) thì ra 176,5 ms: lệch vì phương pháp percentile chứ không phải dữ liệu. Lệch cũng xảy ra nếu tính cả request lỗi, đo ở client (thêm RTT) hoặc lấy trung bình (TTFT trung bình chỉ 133,0 ms, che mất đuôi). Baseline đạt SLO: `meets_slo: true`, `success_rate` 1,0, `good_rate` 1,0.

**A3.** Error budget 30 ngày.
- Thời gian: 30 × 24 × 60 = 43 200 phút × (1 − 0,99) = **432 phút** (7,2 giờ) được phép "hỏng".
- Theo request ở 300 req/phút: 300 × 43 200 = 12 960 000 request/30 ngày × 1% = **129 600 request lỗi**.

## Phần B: Resilience dưới chaos

**B1.** Bảng trước/sau theo từng hook (mỗi ô: `success_rate` / TTFT p95 ms / `amplification`; tải shop 8 req/s × 10 s).

| Thay đổi (tích luỹ) | errors (20% 503) | outage (main-large sập) | ratelimit (ITPM 15k) |
|---|---|---|---|
| starter (`results/before/chaos.json`) | 0,7681 / 158,6 / 1,0 | 0,0 / – / 1,0 | 0,8519 / 208,0 / 1,0 |
| + `is_retryable` {429,502,503}, `backoff_delay` full jitter + `retry-after`, `max_attempts` = 3 (`results/steps/step1_retry/chaos.json`) | 1,0 / 242,2 / 1,29 | 0,0 / – / **3,0** | 0,9383 / 2270,7 / 1,321 |
| + `CircuitBreaker` (5 lỗi liên tiếp, mở 5 s) (`results/steps/step2_breaker/chaos.json`) | 1,0 / 260,0 / 1,29 | 0,0 / – / **0,174** | 0,9383 / 2375,2 / 1,333 |
| + `fallback_model` = fallback-small (`results/steps/step3_fallback/chaos.json`) | 1,0 / 261,0 / 1,29 | **1,0** / 214,2 / 1,174 | 0,9753 / 3428,4 / 1,543 |
| policy cuối: + phần C (bucket, shedding, `request_timeout_s` 0,5) (`results/chaos.json`) | **1,0** / 271,6 / **1,29** | **1,0** / 205,4 / **1,174** | 0,9383 / 2463,7 / 1,296 |

Biến thể step1–3 = policy cuối + `CONFIG.update({"fallback_model": None, "breaker_failure_threshold": 10**9, "request_timeout_s": 10.0, "max_inflight": 1000, "tenant_rate_per_s": 1000.0, "tenant_burst": 1000})` và `SHED_LATENCY_MS = float("inf")` (tức tắt các hook chưa tới lượt), rồi bật lại lần lượt `breaker_failure_threshold = 5` và `fallback_model`.

Đọc bảng theo cơ chế:
- **Retry** cứu `errors`: 20% 503 ngẫu nhiên, 3 lần thử còn lại ≈ 0,2³ = 0,8% lỗi; thực tế 69/69 thành công với 89 lệnh gọi provider (×1,29, gần kỳ vọng 1 + 0,2 + 0,04 = 1,24). p95 tăng 158,6 → 242,2 ms vì backoff nằm trong TTFT, nhưng vẫn xa 800 ms nhờ cap backoff 0,4 s.
- Nhưng retry **một mình** gây **retry storm** ở `outage`: 207 lệnh gọi cho 69 request (×3,0) mà vẫn 0% thành công. Đó là lý do cần breaker.
- **Breaker** cắt khuếch đại xuống ×0,174 (12 lệnh gọi: 5 lần thất bại để mở + vài probe half-open), request bị từ chối ngay thay vì chờ.
- **Fallback** biến "từ chối nhanh" thành "phục vụ bằng model nhỏ": `outage` success 1,0, `fallback_share` 1,0, p95 205,4 ms. Đây là degrade có chủ đích: `fallback_share` phải nằm trên dashboard để biết đang trả lời bằng model kém hơn.
- Hai ngưỡng chấm đều đạt ở `results/chaos.json`: errors 1,0 ≥ 0,97, outage 1,0 ≥ 0,95, amplification 1,29 và 1,174 ≤ 1,6.

**B2.** Status được retry và lý do.
- **Retry: 429, 502, 503.** Đây là lỗi tạm thời: 503 = provider quá tải/sập tạm, 502 = gateway không nhận được token nào, 429 = vượt hạn mức và **có `retry-after`** cho biết khi nào hết.
- **Không retry 504** (timeout): lệnh gọi đã tiêu hết deadline 0,5 s; gọi lại cùng model thì gấp đôi thời gian chờ và TTFT chắc chắn trễ. Thay vào đó gateway chuyển ngay sang fallback.
- **Không retry 500 và mọi 4xx khác 429** (400 request sai, 401/403 sai key, 404 model không tồn tại, 413 quá dài): cùng request sẽ hỏng y hệt. Retry 400/401 có hại vì: (1) nhân tải ×`max_attempts` mà xác suất thành công bằng 0, cùng loại khuếch đại vô ích như ×3,0 ở `outage` của `results/steps/step1_retry/chaos.json`; (2) cộng thêm thời gian backoff vào phản hồi lỗi mà client lẽ ra nhận ngay; (3) trong gateway này `CircuitBreaker.record(status == 200)` đếm **mọi** lỗi, nên retry một request 400 của một tenant có thể mở breaker cho **tất cả** tenant; (4) 401 lặp lại trông như dò key và có thể bị provider khoá. Retry chat completion an toàn vì không có side effect; agent gọi tool có ghi dữ liệu thì cần idempotency key trước khi retry.
- Backoff: không có `retry-after` thì full jitter `U(0, min(0,4 s, 0,05·2^attempt))`, trải đều retry để không đồng loạt dội vào provider. Có `retry-after` thì chờ đúng `retry-after` + `U(0, 0,25 s)`, vì gọi sớm hơn chắc chắn lại 429.

**B3.** Đánh đổi `retry-after` với TTFT ở `ratelimit`. Provider trả `retry-after` ≥ 1 s, lớn hơn cả SLO 800 ms, nên mọi request phải chờ đều trễ SLO latency.

| `ratelimit` | success | good | TTFT p95 | amp |
|---|---|---|---|---|
| không retry 429 (`results/steps/b3_no429/chaos.json`, ghi đè `RETRYABLE_STATUSES = {502, 503}`) | 0,8519 | 0,8519 | 165,3 ms | 1,111 |
| tôn trọng `retry-after`, chưa có phần C (`results/steps/step3_fallback/chaos.json`) | 0,9753 | 0,8148 | 3428,4 ms | 1,543 |
| policy cuối (`results/chaos.json`) | 0,9383 | 0,7778 | 2463,7 ms | 1,296 |

- Chờ `retry-after` **cứu availability** (0,8519 → 0,9383–0,9753) nhưng **phá TTFT**: p95 lên 2,4–3,4 s; trong `results/chaos-ratelimit.requests.jsonl` có 13 request thành công nhưng `ttft_ms` > 800.
- `good_rate` còn **giảm nhẹ** (0,8519 → 0,7778/0,8148) vì hạn mức ITPM là một lượng token cố định theo thời gian: request retry tiêu token mà request mới lẽ ra dùng được, nên retry chỉ đổi *ai* được phục vụ, không tạo thêm capacity. Fallback cũng không cứu được vì bucket ITPM tính theo **key**, không theo model (`fallback_share` chỉ 0,0395).
- Ở policy cuối có thêm 5 request `reason: "shed"`: request chờ `retry-after` vẫn nằm trong gateway nên `inflight` tăng, cùng lúc p95 gần đây > 800 ms, và luật shedding theo độ trễ (phần C) cắt bớt. Đây là tương tác thật giữa hai hook, không phải lỗi.
- **Lựa chọn của tôi: tôn trọng `retry-after`.** Quy ra error budget: không retry thì 14,8% lỗi trên budget 1% = burn **14,8×** availability, một mình đủ kích `page-fast` (> 14,4). Retry thì 6,2% lỗi (burn 6,2×) cộng 13/76 = 17% request chậm trên budget latency 5% (burn 3,4×). Budget availability (1%) chật hơn budget latency (5%), nên đổi lỗi lấy chậm là rẻ hơn. Với CSKH, câu trả lời trễ 2,5 s cũng tốt hơn báo lỗi khiến khách tự gửi lại: retry từ phía người dùng không có jitter và không biết `retry-after`.
- Hạn chế (cần ở production): hook không cho biết deadline còn lại, nên chưa thể "nếu `retry-after` > phần TTFT còn lại thì trả 429 + `retry-after` về client ngay". Gốc rễ vẫn là capacity: xin tăng ITPM, chia key, rút gọn prompt.

## Phần C: Công bằng giữa tenant và load shedding

**C1.** Cách chọn `tenant_rate_per_s = 10`, `tenant_burst = 20`.
- Capacity main-large: 6 slot / W ≈ 6 / 0,409 s ≈ 14,7 req/s. W = 409,0 ms là `total_ms` trung bình trong `results/baseline.requests.jsonl`.
- **Cận dưới**: tenant bình thường phải đi qua trọn vẹn. Baseline và chaos dồn 8 req/s Poisson vào shop, nên rate phải > 8: chọn 10 (dư 25%). Burst 20 ≈ 2,5 s lưu lượng 8 req/s, đủ hấp thụ các cụm Poisson. Kiểm chứng: `results/baseline.json` 137/137 status 200, không có `tenant_rate_limit` nào trong `results/chaos-*.requests.jsonl`.
- **Cận trên**: một tenant không được một mình vượt capacity main (10 < 14,7). Phần dư 4,7 req/s cùng fallback dành cho tenant khác.
- Kết quả `results/fairness.json`: `noisy` gửi 305 request, bị bucket chặn 186 (429 `tenant_rate_limit`), được nhận 116 + 3 bị shed = 119 ≈ burst 20 + 10 req/s × 10 s = 120. Đúng như thiết kế.
- Đánh đổi: tổng hạn mức 3 tenant × 10 = 30 req/s > 14,7 (oversubscription, vì các tenant hiếm khi cùng đỉnh). Phần vượt được đỡ bằng hai lớp: `max_inflight = 24` và deadline `request_timeout_s = 0,5` → fallback (xem C2, D1).

**C2.** 503 sớm so với xếp hàng, số `shop`/`noisy` trước và sau.

| `fairness` | shop good | shop TTFT p50 / p95 | noisy good | noisy số request tốt |
|---|---|---|---|---|
| starter (`results/before/fairness.json`) | 0,1111 | 6050,2 / 9962,1 ms, 3 × 504 | 0,0525 | 264 status 200 nhưng chỉ ~16 đạt SLO |
| policy cuối (`results/fairness.json`) | **1,0** | 141,7 / 568,1 ms | 0,3803 | 116 (đều đạt SLO) |
| policy cuối nhưng bỏ deadline 0,5 s (`results/steps/c_no_timeout/fairness.json`, ghi đè `request_timeout_s = 10.0`) | 0,8056 | p95 1055,3 ms, 4 × 503 shed | 0,3082 | |

- Xếp hàng không tạo thêm capacity: provider vẫn chỉ phục vụ ~14,7 req/s. Mọi request vượt mức chỉ nằm chờ, và khi đã chờ quá 800 ms thì dù cuối cùng thành công cũng **không còn là "good"**, trong khi vẫn chiếm chỗ đẩy request sau trễ thêm. Starter cho thấy đúng điều này: 87% request "thành công" (`all.success_rate` 0,871) nhưng chỉ 5,9% đạt SLO (`all.good_rate` 0,0587). Hàng đợi phục vụ toàn request đã hỏng.
- Trả 429/503 ngay (vài ms) thì request còn lại đi qua hàng đợi ngắn và đạt SLO; client nhận tín hiệu rõ để backoff. Kể cả `noisy` cũng được lợi: số request tốt của chính nó tăng từ ~16 lên 116.
- Dòng thứ ba cho thấy cần **cả** deadline: không có timeout 0,5 s, request vẫn xếp hàng ở main-large quá 800 ms (shop p95 1055,3 ms). Có deadline thì lệnh gọi kẹt hàng đợi bị cắt sau 0,5 s (504 → không retry → fallback-small trả token đầu sau ~0,05 s), nên TTFT bị chặn dưới ~0,6 s. Cái giá là `fallback_share`: shop 0,0833, noisy 0,1638.

**C3.** Token bucket khi có nhiều replica và bản production.
- Bucket hiện ở **bộ nhớ từng process**. Với 3 replica sau load balancer, mỗi replica có bucket riêng, nên `noisy` thực tế được tới 3 × 10 = 30 req/s và burst 3 × 20. Hạn mức còn phụ thuộc cách LB chia (sticky hay round-robin) nên không xác định, scale thêm replica lại vô tình nới hạn mức.
- Bản production cần:
  1. **Bucket tập trung** trên Redis, mỗi lần `allow()` là **một script Lua nguyên tử** (đọc `tokens, ts` → nạp theo thời gian → trừ → ghi + `PEXPIRE`), để hai replica không cùng đọc-rồi-ghi đè (race). Hoặc dùng GCRA (một key/tenant). Cần chọn chính sách khi Redis hỏng: fail-open với bucket cục bộ rate/N làm dự phòng.
  2. **Giới hạn theo token chứ không theo request**: một request 8k token input tốn ITPM gấp ~100 lần request 72 token (`gen_ai.usage.input_tokens` = 72 trong `results/baseline.spans.jsonl`). Trừ trước `input_tokens + max_tokens` ước lượng, sau khi stream xong thì hoàn/đối soát theo `gen_ai.usage.output_tokens`. Đặt tổng hạn mức các tenant ≤ ITPM của key provider (60k/phút/key) để gateway chặn trước, không đợi provider trả 429.
  3. Hạn mức **riêng theo tenant/gói** (shop/bank ưu tiên hơn batch), và shedding theo ưu tiên thay vì một ngưỡng chung.

## Phần D: Capacity, đầu gối, Little's law

**D1.** Đầu gối trước và sau (goodput req/s theo offered; tải 3 tenant, mỗi bậc 6 s).

| offered | starter goodput / p95 (`results/before/ramp.csv`) | policy cuối goodput / p95 (`results/ramp.csv`) | bỏ deadline (`results/steps/c_no_timeout/ramp.csv`) |
|---:|---|---|---|
| 4 | 3,5 / 162,9 | 3,5 / 157,2 | 3,5 / 165,3 |
| 8 | 6,33 / 276,2 | 6,33 / 207,2 | 6,33 / 194,4 |
| 12 | **11,83** / 431,0 | 11,83 / 398,0 | 11,83 / 414,1 |
| 16 | 7,5 / 1331,5 | 17,5 / 567,7 | 14,5 / 846,0 |
| 20 | 6,17 / 1940,3 | 19,33 / 583,2 | 12,83 / 1060,6 |
| 24 | 6,5 / 3424,8 | 23,83 / 588,2 | 14,5 / 878,3 |
| 28 | 3,33 / 5284,0 | **28,83** / 593,4 | 12,33 / 1227,2 |

- **Starter**: đầu gối giữa 12 và 16 req/s (`results/before/ramp_meta.json`: `first_step_below_slo_rps` 16, `max_goodput_rps` 11,83). Sau đầu gối goodput **sụp** (11,83 → 3,33) dù `success_rate` vẫn 1,0: hàng đợi không giới hạn biến mọi request thành "thành công nhưng trễ".
- **Policy cuối**: `first_step_below_slo_rps` = 24 (good 0,9862: 143/145 thành công, 2 request lỗi), `max_goodput_rps` = 28,83 đạt **ở chính bậc 28** (28,83 / 28,83 = 100% ≥ 80%). Goodput 28,83 > 28 vì Poisson sinh 173 request tốt trên 177 trong 6 s. p95 bị chặn ~590 ms ở mọi bậc nhờ deadline 0,5 s + fallback.
- Không có deadline thì goodput dừng ở ~14,5 (bằng capacity main-large) và p95 vượt 800 từ bậc 16. Vậy phần goodput vượt 14,7 req/s của policy cuối đến từ fallback-small. Đây là capacity "degraded" chứ không phải capacity main.

**D2.** Kiểm Little's law (L = λ·W; với S slot thì λ_max = S / W).
- main-large: S = 6, W = 409,0 ms (`total_ms` trung bình, `results/baseline.requests.jsonl`; gồm TTFT trung bình 133,0 ms + 31 × TPOT ~8,8 ms) → **λ_max ≈ 6 / 0,409 ≈ 14,7 req/s**.
- Starter, bậc 12 (λ thực = 71/6 = 11,83 req/s): L = 11,83 × 0,409 ≈ 4,8 slot bận / 6 → ρ ≈ 0,81, vẫn ổn định, p95 431 ms. Bậc 16 (λ = 105/6 = 17,5): ρ = 17,5 × 0,409 / 6 ≈ 1,19 > 1, hàng đợi tăng ~17,5 − 14,7 = 2,8 req/s, sau 6 s ~17 request chờ ≈ thêm ~1,1 s → TTFT p50 nhảy lên 867,6 ms. Đầu gối đo được (12–16) khớp lý thuyết 14,7.
- `max_goodput_rps` của starter = 11,83 = 80% λ_max: thực tế đạt ~80% lý thuyết vì Poisson tạo cụm và hàng đợi bắt đầu phạt TTFT trước khi ρ = 1.
- Policy cuối: fallback-small S = 12, W ≈ 235,6 ms (`total_ms` trung bình ở `results/chaos-outage.requests.jsonl`, 100% fallback, đã gồm cả vài request mất thời gian thử main trước) → ≥ 12 / 0,236 ≈ 51 req/s. Tổng ≈ 14,7 + 51 ≈ 65 req/s > 28, nên ở bậc 28 thứ giới hạn là bucket tenant (3 × 10 = 30 req/s) chứ không phải provider. `max_goodput_rps` 28,83 nằm dưới cả hai cận.

**D3.** Số replica cho 60 req/s trong SLO (chạy bằng main-large, fallback chỉ để dự phòng).
- Giả định: request như lab (72 token vào, 32 token ra, W = 0,409 s), một replica provider = 6 slot main-large, giữ ρ ≤ 0,8 (starter ổn ở ρ ≈ 0,81, sụp ở 1,19), tải Poisson, các replica được cân bằng đều.
- **Provider**: mỗi replica phục vụ an toàn 0,8 × 14,7 ≈ 11,8 req/s → 60 / 11,8 = 5,1 → **6 replica**, cộng N+1 để chịu mất một replica = **7 replica (42 slot)**. Kiểm Little: L = 60 × 0,409 ≈ 24,5 slot bận / 42 → ρ ≈ 0,58; mất 1 replica còn 36 slot, ρ ≈ 0,68.
- **ITPM**: 60 req/s × 72 token × 60 = 259 200 token/phút, trong khi một key chỉ có 60 000/phút. Cần nâng quota hoặc ≥ 5 key (dư thì 6). Nếu 3 tenant chia đều (20 req/s ≈ 86 400 token/phút/tenant) thì mỗi tenant vượt 60k nên phải tăng quota theo key.
- **Gateway**: mỗi request giữ một thread gateway ~W, nên L ≈ 24,5 request đồng thời. Với `max_inflight` 24/replica, 1 replica đã chạm trần nên shed. Chọn **3 replica** (mỗi replica ~20 req/s, ~8 in-flight, tức ~1/3 trần), mất 1 vẫn còn ~12 in-flight/replica. Khi đó token bucket phải chuyển lên Redis (C3), và `tenant_rate_per_s` phải nâng (60 req/s > 3 × 10).

## Phần E: Cảnh báo, runbook, postmortem

**E1.** Ngưỡng và % budget mỗi rule (`submission/alerts.json`). Công thức: % budget tiêu trong cửa sổ dài = burn × cửa sổ dài / 43 200 phút; budget cạn sau 30 ngày / burn.

| Rule | Severity | Cửa sổ dài / ngắn | Burn | % budget tiêu trong cửa sổ dài | Cạn budget sau |
|---|---|---|---:|---:|---|
| `page-fast` | page | 60 / 5 phút | 14,4 | 14,4 × 60 / 43 200 = **2%** | 50 giờ |
| `page-slow` | page | 360 / 30 phút | 6 | 6 × 360 / 43 200 = **5%** | 5 ngày |
| `ticket-1d` | ticket | 1440 / 120 phút | 3 | 3 × 1440 / 43 200 = **10%** | 10 ngày |
| `ticket-3d` | ticket | 4320 / 360 phút | 1 | 1 × 4320 / 43 200 = **10%** | 30 ngày |

- Cửa sổ ngắn = 1/12 cửa sổ dài: cửa sổ dài lọc nhiễu (một phút lỗi không đủ kéo burn 1 giờ lên 14,4), cửa sổ ngắn bảo đảm sự cố **vẫn đang diễn ra** và giúp rule tắt nhanh khi hết sự cố.
- Burn ≥ 14,4 hoặc ≥ 6 nghĩa là budget cạn trong vài ngày, cần người dậy ngay (page). Burn 1–3 vẫn cạn trước hết tháng nhưng xử lý trong giờ hành chính được (ticket).
- Kết quả `results/alerts.json`, đối chiếu với lý thuyết (thời gian để cửa sổ dài "đầy" tới ngưỡng):

| Sự cố (tỉ lệ lỗi → burn) | Kỳ vọng | Kết quả | Vì sao |
|---|---|---|---|
| `fast_burn` 25% × 60′ → burn 25 | page | page sau **34′** | 1 h-burn vượt 14,4 khi 14,4/25 × 60 ≈ 35′ đã lỗi |
| `slow_burn` 8% × 360′ → burn 8 | page | page sau **273′** (`page-slow`) | 6 h-burn vượt 6 sau 6/8 × 360 = 270′; 8 < 14,4 nên `page-fast` im |
| `chronic` 2% × 3 ngày → burn 2 | ticket, không page | ticket sau **2200′**, `chronic_paged` false | 2 < 6 nên không page; cửa sổ 3 ngày vượt 1 sau ~1,5 ngày |
| `blip` 30% × 3′ | không page | không page | 1 h-burn ≈ 30 × 3/60 = 1,5 ≪ 14,4 |
| các spike ngắn 5% × 1′ | không page | `noise_pages` = **0** | 1 h-burn của một phút 5% ≈ 5/60 ≪ 14,4 |

- So với starter (`results/before/alerts.json`, một rule 5′/5′ burn 1): starter page cả `blip`, page `chronic` (lẽ ra chỉ ticket) và có `noise_pages` = 5.
- `ticket-1d` không bắn lần nào trong 30 ngày phát lại (`noise.ticket-1d` = 0, không sự cố nào có burn 3–6 kéo dài cả ngày). Tôi vẫn giữ nó để bắt kiểu sự cố đó nhanh hơn `ticket-3d`; nó không thể gây page nhiễu vì severity là ticket.

**E2.** Runbook cho cảnh báo `page-fast` (burn > 14,4 ở cả 1 h và 5′: đã tiêu ≥ 2% budget tháng trong 1 giờ và vẫn đang tiêu).

1. **Triệu chứng**: tỉ lệ request `status != 200` ≥ ~14,4% trong giờ qua (budget 1%) và cả trong 5 phút gần nhất. Khách thấy lỗi 5xx/429 hoặc câu trả lời chậm.
2. **Ack trong 5 phút**, mở kênh sự cố, ghi giờ bắt đầu. Nếu kéo dài, ước lượng budget đã tiêu (1 giờ ở burn 14,4 = 2%).
3. **Chẩn đoán: lỗi ở đâu** (log JSON `results/*.requests.jsonl` / span `*.spans.jsonl`):
   - Đếm theo `reason`: `provider_503`/`provider_502` = provider lỗi; `provider_429` = hết ITPM; `provider_504` = provider chậm/kẹt hàng; `breaker_open` = breaker đã mở; `shed` = gateway quá tải; `tenant_rate_limit` = một tenant vượt hạn mức.
   - Đếm theo `tenant`: một tenant hay tất cả? Theo `model`/`fallback` và `gen_ai.response.model`: fallback có đang gánh không, `fallback_share` bao nhiêu?
   - Xem `attempts` (trung bình > 1,5 nghĩa là đang retry nhiều, coi chừng khuếch đại) và `ttft_ms` p95.
   - Lấy vài `correlation_id` (= `trace_id` của span) để lần từng request.
   - Provider: `GET /admin/stats` (`e503`, `e429`, `by_model`), `GET /readyz` của gateway.
   - Đối chiếu `policy_sha256` trong `meta` với bản đang chạy: có ai vừa deploy `policy.py`/config không?
4. **Giảm thiểu theo thứ tự** (mỗi bước chờ 5–10′, xem burn 5′ có giảm không):
   1. Có deploy/config mới trong 1–2 giờ qua thì **rollback** trước.
   2. Lỗi `provider_5xx` trên main-large: xác nhận breaker đã mở và fallback đang phục vụ (`fallback: true`). Nếu chưa, **bật fallback** (`fallback_model` = fallback-small), hạ `breaker_failure_threshold`, hoặc đổi tạm `primary_model`.
   3. Một tenant chiếm tải (`tenant_rate_limit`/`shed` tập trung một tenant, hoặc `tenant` lệch hẳn): **siết bucket tenant đó** (hạ rate/burst riêng). Batch thì tạm dừng hẳn.
   4. `provider_429` hàng loạt: giảm `max_attempts` để bớt khuếch đại, chuyển tenant sang key khác, liên hệ provider xin tăng ITPM.
   5. `shed`/`provider_504` do quá tải: thêm replica provider/gateway, tạm hạ `max_inflight` để giữ TTFT cho request được nhận.
5. **Escalate**: sau 30′ giảm thiểu mà burn 5′ vẫn > 14,4; hoặc đã tiêu > 5% budget; hoặc lỗi nằm phía provider (trang status/hỗ trợ của vendor). Gọi incident commander và on-call của team platform.
6. **Đóng**: burn cả 5′ và 1 h < 1 liên tục ≥ 30′, `fallback_share` và `mean_attempts` về mức baseline (`results/baseline.json`: 0,0 và 1,0), các thay đổi tạm thời đã được ghi lại hoặc gỡ. Sự cố tiêu ≥ 2% budget thì viết postmortem (E3).

**E3.** Postmortem sự cố `fast_burn` (không đổ lỗi, ≤ 1 trang).

> **Nguồn số liệu**: thời điểm, thời lượng, tỉ lệ lỗi, độ trễ page và budget lấy từ `results/alerts.json` → `incidents.fast_burn`. Phát lại là mô phỏng nên không có log hành động của on-call. Bước từ T+34′ đến T+60′ mô tả quy trình kỳ vọng theo runbook E2, **không phải số đo**. Nguyên nhân gốc là giả định.

**Tóm tắt.** Trong 60 phút từ phút 7800 của cửa sổ 30 ngày (ngày 5 tính từ 0, 10:00 giờ mô phỏng, giờ cao điểm), 25% request tới agent CSKH thất bại. `page-fast` page on-call sau 34 phút. Lỗi tự hết ở T+60′.

**Tác động.** Tiêu **4,66%** error budget 30 ngày (`budget_consumed` 0,0466 ≈ 0,0466 × 432 ≈ 20 phút budget) chỉ trong 1 giờ, gấp ~2,3 lần mức 2%/giờ ứng với burn 14,4. Một phần tư toàn bộ lưu lượng nhận lỗi trong suốt 1 giờ. Budget còn lại vẫn đủ cho tháng nhưng không còn chỗ cho một sự cố cỡ `chronic` (19,13%) mà vẫn thoải mái.

**Timeline** (T = phút 7800):
- T+0: tỉ lệ lỗi tăng từ nền 0,1% lên 25%. burn 5′ vượt 14,4 trong vài phút đầu nhưng burn 1 h chưa vượt.
- T+34′: burn 1 h vượt 14,4, `page-fast` bắn (`page_delay_min` 34). Lúc này đã tiêu ~34/60 × 4,66% ≈ 2,6% budget.
- T+34′ → T+60′ (kỳ vọng, theo E2): on-call ack, đếm `reason` → giả định thấy `provider_503` trên `main-large`, xác nhận breaker mở và fallback phục vụ, theo dõi burn 5′.
- T+60′: tỉ lệ lỗi về nền. Cửa sổ 5′ rơi dưới ngưỡng nên cảnh báo tự tắt sau ít phút, không page lại.

**Nguyên nhân gốc (giả định).** Provider `main-large` bị sự cố một phần và trả 503 cho ~25% lệnh gọi, giống kịch bản `chaos/errors` (20% 503). Yếu tố góp phần: đường gọi lúc đó chưa có retry và fallback (như starter: `errors` success 0,7681 ở `results/before/chaos.json`), nên mọi 503 đi thẳng tới khách. Với policy hiện tại, cùng kiểu lỗi (20% 503) cho success 1,0, amplification 1,29 (`results/chaos.json`).

**Điều làm tốt.** Rule nhiều cửa sổ page đúng sự cố thật mà không page `blip` 3′ hay các spike 1′ (`noise_pages` 0). Không ai bị đánh thức vô ích trong 30 ngày, nên page có độ tin cậy cao.

**Cần cải thiện.**
- 34 phút phát hiện là chậm: hơn nửa thiệt hại (≈ 2,6% / 4,66%) xảy ra trước khi có người biết.
- Chưa có dashboard tách theo `reason`/`model`/`tenant` để chẩn đoán trong vài phút.
- Bật fallback phụ thuộc thao tác tay.

**Action item** (owner theo vai trò):

| # | Việc | Owner | Hạn | Bằng chứng/tiêu chí |
|---|---|---|---|---|
| 1 | Thêm rule page `page-fast-30m` (30′/3′, burn 14,4, tức 1% budget) | SRE on-call lead | 1 tuần | Đã thử: `results/steps/e_action_page30m/alerts.json` page `fast_burn` sau **17′** thay vì 34′, `noise_pages` vẫn 0, `blip` không page |
| 2 | Triển khai retry + breaker + fallback (policy hiện tại) lên production | Platform/gateway team | 2 tuần | `results/chaos.json`: errors 1,0, outage 1,0, amp ≤ 1,29 |
| 3 | Dashboard theo `reason`, `model`, `fallback_share`, `mean_attempts`, TTFT p95 theo tenant | Observability team | 2 tuần | Chẩn đoán bước 3 của E2 trong < 5′ |
| 4 | Cảnh báo ticket khi `fallback_share` > 20% trong 1 h (đang degrade chất lượng) | SRE | 1 tháng | |
| 5 | Thỏa thuận với provider: kênh status/hỗ trợ, quota ITPM dự phòng | Vendor manager | 1 tháng | |

## Ghi chú dùng AI

- **Công cụ**: Claude Code (model Claude Opus 5.5), chạy trong IDE trên máy đo ở trên.
- **AI đã làm**: đọc đề và harness (`lab.py`, `vlab/`), viết `submission/policy.py` và `submission/alerts.json`, chạy toàn bộ thí nghiệm (`lab.py all`, các lượt `--out results/before` và `results/steps/*`), so sánh các biến thể cấu hình, soạn báo cáo này. Không đưa key hay token nào vào prompt.
- **Các bản thử bị loại**: `tenant_rate_per_s` 6 (chặn nhầm shop ở 8 req/s), `max_inflight` 16/20 không có deadline, `breaker_reset_s` 2 (khuếch đại outage cao hơn). Chạy trong thư mục tạm ngoài repo, không dẫn trong báo cáo.
- **Cách kiểm lại**: mọi số trong báo cáo trích bằng script đọc trực tiếp `results/*.json`, `results/*.csv`, `results/*.jsonl` sau lượt `lab.py all` cuối. p95 ở A2 được tính lại độc lập từ log. Các con số suy ra (432 phút, 129 600 request, λ_max, % budget) là phép tính từ số trong `results/`. `python -m labkit` để soát hình thức. Học viên chịu trách nhiệm đọc lại và hiểu toàn bộ lập luận trước khi nộp.
