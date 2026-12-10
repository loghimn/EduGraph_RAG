# Workflow Learning Path của EduGraph

Tài liệu mô tả cách người học tạo lộ trình, cách EduGraph tính các bước từ đồ thị kiến thức và cách hệ thống lưu tiến độ. Các quy tắc bên dưới áp dụng cho luồng **Lộ trình học** trên web và các API tương ứng.

## 1. Các thành phần tham gia

| Thành phần | Trách nhiệm |
| --- | --- |
| Frontend React | Chọn khóa học hoặc notebook, tải dữ liệu cho biểu mẫu, lọc khái niệm đã biết, gửi yêu cầu và hiển thị các giai đoạn học. |
| API Gateway | Tiếp nhận yêu cầu từ web và chuyển tiếp đến core-service. |
| Core-service Java | Xác định người học, kiểm tra quyền và phạm vi, gọi AI core để tính lộ trình, lưu kế hoạch và cập nhật tiến độ. |
| AI core Python | Đọc đồ thị, xác định tập khái niệm cần học, tính thứ tự tiên quyết và chia giai đoạn bằng NetworkX. |
| Neo4j | Lưu khái niệm, liên kết giữa tài liệu và khái niệm, và các cạnh tiên quyết. |
| Cơ sở dữ liệu của core-service | Lưu lộ trình, mục tiêu, bước học, trạng thái kiến thức và lịch sử cập nhật của người học. |

```mermaid
sequenceDiagram
    actor User as Người học
    participant Web as Frontend
    participant Gateway as API Gateway
    participant Core as Core-service
    participant AI as AI core
    participant Graph as Neo4j
    participant DB as CSDL core-service

    User->>Web: Mở biểu mẫu Lộ trình mới
    Web->>Gateway: Lấy đồ thị, tài liệu và trạng thái kiến thức
    Gateway->>Core: Chuyển tiếp các yêu cầu đã xác thực
    Core-->>Web: Trả dữ liệu qua Gateway
    User->>Web: Chọn phạm vi, mục tiêu và kiến thức đã biết
    Web->>Gateway: POST /api/courses/{courseId}/learning-paths
    Gateway->>Core: Chuyển tiếp yêu cầu tạo lộ trình
    Core->>Core: Kiểm tra quyền, dữ liệu và phạm vi
    Core->>AI: POST /learning-paths/plan
    AI->>Graph: Đọc ngữ cảnh và nạp đồ thị theo phiên bản
    Graph-->>AI: Khái niệm, cạnh tiên quyết và nguồn tài liệu
    AI-->>Core: Giai đoạn, thứ tự bước và cảnh báo
    Core->>Core: Kiểm tra kết quả và phiên bản đồ thị
    Core->>DB: Kiểm tra lại quyền và lưu lộ trình cùng mastery
    Core-->>Web: Trả chi tiết lộ trình đã lưu qua Gateway
    Web-->>User: Hiển thị các giai đoạn và bước có thể học
```

## 2. Mở biểu mẫu và chọn phạm vi

1. Mở trang `/learning-path`, chọn nguồn học rồi chọn **Lộ trình mới**. Một lộ trình thuộc về một người học và một khóa học hoặc notebook.
2. Nhập tên lộ trình nếu cần. Độ dài tối đa là 255 ký tự.
3. Chọn một trong ba phạm vi bên dưới. Với **Một tài liệu**, chọn tài liệu đã xử lý xong. Với **Khái niệm mục tiêu**, chọn ít nhất một mục tiêu.
4. Kiểm tra các mục đang được đánh dấu ở **Khái niệm bạn đã biết**. Hai bộ đếm của biểu mẫu hiển thị số đã chọn. Giới hạn gửi là 1.000 ID cho mỗi danh sách mục tiêu và danh sách đã biết.
5. Điều chỉnh **Tùy chọn nâng cao** nếu cần rồi chọn **Tạo lộ trình**.

| Phạm vi | Dữ liệu gửi để xác định phạm vi | Danh sách **Khái niệm bạn đã biết** | Các bước do AI core tính |
| --- | --- | --- | --- |
| **Toàn bộ khóa học** (`COURSE`) | Bỏ trống `documentId` và `goalConceptIds`. | Toàn bộ khái niệm đang hoạt động trong đồ thị của nguồn học. | Toàn bộ khái niệm đang hoạt động. Các mục đã biết được ghi nhận vào hồ sơ kiến thức khi lưu thành công. |
| **Một tài liệu** (`DOCUMENT`) | Gửi `documentId`. | Các khái niệm có đoạn nội dung thuộc đúng tài liệu đã chọn. | Các khái niệm thuộc tài liệu, cộng với tiên quyết ngoài tài liệu nếu bật tùy chọn tương ứng. Các mục đã biết được ghi nhận vào hồ sơ kiến thức khi lưu thành công. |
| **Khái niệm mục tiêu** (`GOAL`) | Gửi `goalConceptIds`. | Các mục tiêu và những khái niệm nối trực tiếp với ít nhất một mục tiêu, theo cả hai chiều cạnh. Mục trùng được gộp. | Các mục tiêu và mọi tiên quyết trực tiếp hoặc gián tiếp cần cho chúng, sau khi loại trừ phần hệ thống coi là đã biết. |

Trong phạm vi mục tiêu, một khái niệm cách mục tiêu nhiều tầng có thể xuất hiện trong lộ trình dù nằm ngoài danh sách chọn ở biểu mẫu. Danh sách chọn dùng liên kết trực tiếp. Bộ sinh lộ trình duyệt toàn bộ chuỗi tiên quyết **đi vào** mục tiêu.

### Dữ liệu của danh sách khái niệm

- Khi mở biểu mẫu, frontend tải đồ thị, hồ sơ kiến thức và danh sách tài liệu `COMPLETED`. Danh sách tài liệu được lấy qua tất cả các trang kết quả. AI core dùng trạng thái `DONE` để kiểm tra tài liệu trước khi tính lộ trình.
- Quan hệ `Chunk -[:MENTIONS]-> Concept` xác định khái niệm thuộc tài liệu nào. Một khái niệm có thể xuất hiện ở nhiều tài liệu. API đồ thị trả `document_ids` trên từng nút để frontend lọc theo ID tài liệu.
- Khi API đồ thị chưa trả `document_ids`, frontend gọi API xem trước với `includeExternalPrereqs: false` và `knownConceptIds: []`. Frontend dùng các ID trong `linear_order` cho đúng tài liệu và đối chiếu `graph_version` với đồ thị đang hiển thị. Đổi tài liệu sẽ hủy yêu cầu cũ. Giao diện hiển thị trạng thái chờ hoặc lỗi tải thay cho danh sách rỗng trong lúc truy vấn.
- Các khái niệm có trạng thái `MASTERED` trong đồ thị được đánh dấu mặc định. Khi đổi phạm vi trong cùng biểu mẫu, lựa chọn ở phạm vi khác được giữ trong bản nháp. Yêu cầu tạo chỉ gửi các lựa chọn thuộc phạm vi hiện tại.

### Hai tùy chọn nâng cao

| Tùy chọn | Phạm vi áp dụng | Khi bật | Khi tắt |
| --- | --- | --- | --- |
| **Bao gồm kiến thức tiên quyết ngoài tài liệu đã chọn** (`includeExternalPrereqs`) | `DOCUMENT` | Thêm toàn bộ tiên quyết trực tiếp và gián tiếp của các khái niệm thuộc tài liệu. Bước thuộc phần bổ sung mang nhãn **Ngoài tài liệu**. | Giữ tập khái niệm trong tài liệu đã chọn. |
| **Coi kiến thức tiên quyết của khái niệm đã biết là đã nắm vững** (`assumeKnownPrerequisites`) | `GOAL` | Loại khỏi lộ trình các mục đã biết và toàn bộ tiên quyết của chúng. | Chỉ loại các mục đã biết được gửi lên. Tiên quyết của chúng vẫn có thể xuất hiện nếu mục tiêu cần. |

Cả hai ô được bật ở lần tải đầu của trang. Khi mở biểu mẫu theo mục tiêu từ **Hỏi AI**, frontend đặt `assumeKnownPrerequisites` thành `false` để người học rà soát trước khi lưu. Hai tùy chọn tác động đến **bước được sinh**, còn danh sách khái niệm có thể chọn tiếp tục theo phạm vi trong bảng trên. Với `COURSE`, hai tùy chọn không ảnh hưởng đến tập bước.

## 3. Thuật toán sinh lộ trình

1. **Nạp dữ liệu đúng phạm vi.** AI core đọc phiên bản đồ thị và tập khái niệm thuộc tài liệu nếu có. Đồ thị chứa các khái niệm đang hoạt động và cạnh tiên quyết chưa bị từ chối. Cạnh `A → B` nghĩa là học `A` trước `B`. AI core kiểm tra các ID mục tiêu và đã biết đều thuộc đồ thị của khóa học.
2. **Tìm tập cần học.** Chế độ khóa học lấy toàn bộ nút. Chế độ tài liệu lấy các khái niệm thuộc tài liệu và mở rộng theo tùy chọn. Chế độ mục tiêu lấy hợp của các mục tiêu và mọi tiên quyết của chúng, rồi trừ tập đã biết.
3. **Kiểm tra chu trình.** Chu trình gồm các cạnh đã xác nhận hoặc tạo thủ công có thể chặn việc tính lộ trình ngay từ đồ thị khóa học. Chu trình trong đồ thị được dùng để sắp bước cũng làm yêu cầu thất bại với HTTP `409` từ AI core.
4. **Chia giai đoạn.** Dùng các lớp topo để nhóm những khái niệm đủ điều kiện ở cùng một giai đoạn. Khi bỏ qua mục đã biết trong chế độ mục tiêu và tắt giả định tiên quyết, hệ thống vẫn giữ thứ tự phụ thuộc qua mục đó. Chẳng hạn, với `A → B → C` và đã biết `B`, `A` vẫn phải đứng trước `C` nếu cả hai còn trong lộ trình.
5. **Xếp thứ tự và kiểm tra.** `linear_order` giữ thứ tự tiên quyết. Trong số các bước đã đủ điều kiện, hệ thống ưu tiên mức độ khó thấp hơn, rồi đến `Concept.order`, tên và ID. Mức chưa đánh giá dùng giá trị trung lập `3/5`. Ưu tiên độ khó chỉ áp dụng sau khi thỏa điều kiện tiên quyết. AI core ghi số vi phạm thứ tự vào `validation.violations`.

Kết quả nội bộ gồm `graph_version`, `mode`, `stages`, `linear_order`, đồ thị con, thống kê, cảnh báo và kết quả kiểm tra. Cảnh báo có thể xuất hiện khi khóa học còn tài liệu đang xử lý hoặc đồ thị chứa nhiều khái niệm cô lập. Cache kết quả tính dùng phiên bản đồ thị, phạm vi, các ID lựa chọn và hai tùy chọn nâng cao.

## 4. API và dữ liệu lưu

| Phương thức và đường dẫn | Mục đích |
| --- | --- |
| `GET /api/learning-paths/courses` | Lấy các khóa học của người học, gồm cờ `canStudy` cho giao diện. |
| `GET /api/courses/{courseId}/knowledge-graph` | Lấy `graph_version`, nút, cạnh và quan hệ với tài liệu. |
| `GET /api/document/course/{courseId}/documents` | Lấy tài liệu đã phân trang. Biểu mẫu tạo lộ trình lọc `status=COMPLETED`. |
| `GET /api/courses/{courseId}/masteries/me` | Lấy trạng thái kiến thức để điền trước các mục đã nắm vững. |
| `POST /api/courses/{courseId}/learning-path/plan` | Tính và trả bản xem trước. Java chuyển tiếp đến `POST /learning-paths/plan` của AI core. |
| `POST /api/courses/{courseId}/learning-paths` | Tính lại và lưu lộ trình. Trả HTTP `201` cùng chi tiết lộ trình. |
| `GET /api/courses/{courseId}/learning-paths` | Liệt kê lộ trình của chính người học trong nguồn đã chọn, có phân trang và lọc trạng thái. |
| `GET /api/learning-paths/{planId}` | Lấy lộ trình đã lưu và các bước theo thứ tự. |
| `PATCH /api/learning-paths/{planId}/steps/{stepId}` | Cập nhật trạng thái một bước và trả tiến độ mới. |
| `GET /api/courses/{courseId}/knowledge-graph/concepts/{conceptId}` | Tải chi tiết và trích đoạn nguồn cho một bước học. |

Ví dụ dưới đây là JSON minh họa cho phạm vi mục tiêu. Thay `goal-id-from-graph` và `10` bằng ID khái niệm và phiên bản đồ thị nhận được từ API. Giao diện tìm theo tên, còn API nhận ID.

```json
{
  "planName": "Ôn run-time stack",
  "goalConceptIds": ["goal-id-from-graph"],
  "knownConceptIds": [],
  "assumeKnownPrerequisites": false,
  "expectedGraphVersion": 10
}
```

- `knownConceptIds: []` là lựa chọn tường minh rằng chưa có khái niệm nào được đánh dấu. Bỏ trường hoặc gửi `null` để Java lấy các khái niệm `MASTERED` đã lưu. Giao diện luôn gửi lựa chọn tường minh sau khi lọc theo phạm vi.
- `documentId` và danh sách mục tiêu có phần tử là hai cách chọn phạm vi loại trừ lẫn nhau trong API lưu. Nếu cả hai vắng mặt, Java dùng `COURSE`.
- Java kiểm tra quyền truy cập và tài liệu cùng khóa học trước khi gọi Python. Khi có kết quả, Java kiểm tra `expectedGraphVersion` và tính nhất quán giữa các giai đoạn và `linear_order`. Chỉ sau đó Java mở giao dịch ghi, kiểm tra lại quyền và lưu kế hoạch, mục tiêu, bước học và trạng thái kiến thức liên quan.
- Lộ trình đã lưu giữ tên khái niệm, thứ tự, giai đoạn, độ khó và phiên bản đồ thị lúc tạo. Cảnh báo sinh lộ trình xuất hiện trong phản hồi tạo và không được lưu vào lịch sử. Tạo mới sau khi đồ thị được sửa sẽ sử dụng đồ thị mới.

## 5. Học, mở khóa giai đoạn và đồng bộ kiến thức

| Thao tác | Kết quả |
| --- | --- |
| **Tiếp tục học** | Cuộn đến bước đang học đã mở khóa. Nếu chưa có bước đang học, chọn bước mở khóa đầu tiên chưa hoàn thành. |
| **Đánh dấu đang học** | Chuyển bước sang `IN_PROGRESS` và đồng bộ trạng thái kiến thức nếu khái niệm chưa ở mức cao hơn. |
| **Đặt lại bước** | Chuyển bước đang học về `PENDING`. Trạng thái kiến thức đã tích lũy được giữ lại. |
| **Đánh dấu hoàn thành** | Chuyển bước sang `COMPLETED`, ghi thời điểm hoàn thành, cập nhật mastery và tính lại tiến độ. |
| **Học với AI** | Mở **Hỏi AI** với khái niệm và nguồn học tương ứng được điền sẵn. |
| **Đọc đoạn nguồn** | Tải trích đoạn theo ID khái niệm khi người học mở mục tài liệu. |

- Một bước mở khóa khi tất cả bước ở các giai đoạn trước đã hoàn thành. Các bước trong cùng một giai đoạn có thể làm theo thứ tự người học chọn. Đây là quy tắc mở khóa của Java, bên cạnh thứ tự gợi ý do AI core tính.
- Tiến độ bằng `số bước hoàn thành / tổng số bước × 100`. Bước cuối cùng hoàn thành sẽ chuyển kế hoạch từ `ACTIVE` sang `COMPLETED`. Kế hoạch `ARCHIVED` chỉ dùng để xem tiến độ. Gửi lại yêu cầu hoàn thành cùng bước đã hoàn thành giữ nguyên thời điểm cũ. Yêu cầu mở lại bước đã hoàn thành bị từ chối.
- Khi tạo thành công, bước mới chưa có hồ sơ kiến thức được khởi tạo `NOT_STARTED`. Các mục đã biết được gửi tường minh được ghi nhận là tự đánh giá `MASTERED`. Bỏ chọn một mục trong biểu mẫu không xóa trạng thái `MASTERED` cũ.
- Trang **Kiến thức của tôi** lưu trạng thái theo khái niệm và lịch sử thay đổi. Tự đánh giá ở trang này không viết lại trạng thái các bước đã lưu. Chi tiết trường dữ liệu và API có trong [tài liệu Learner Mastery](core-service/MASTERY_API.md).

### Quyền truy cập và điểm vào

- Chủ khóa học và người đang tham gia có thể tạo và cập nhật lộ trình của chính mình. Lộ trình của khóa học đã rời có thể xuất hiện trong lịch sử ở chế độ chỉ đọc. Notebook dùng quyền của chủ sở hữu.
- URL `/learning-path?courseId=…&planId=…` mở một lộ trình đã lưu trong khóa tương ứng. URL từ **Hỏi AI** có thể truyền `courseId` hoặc `notebookId` cùng `goalName`. Nếu tên khớp duy nhất trong đồ thị, biểu mẫu chọn trước khái niệm. Nếu không, người học cần chọn mục tiêu chính xác. Lộ trình chỉ được lưu khi người học bấm tạo.

## 6. Ví dụ và kiểm tra khi demo

Các ví dụ sau đã được kiểm tra qua API xem trước trên dữ liệu của khóa **Data Structures and Algorithms** trong quá trình làm việc. Kết quả phụ thuộc vào phiên bản đồ thị và lựa chọn đã biết tại thời điểm thử.

| Phạm vi và đầu vào | Kết quả xem trước |
| --- | --- |
| **Khái niệm mục tiêu** → `push`, đã biết trống | **2 bước** gồm `Stack ADT` → `push`. |
| **Khái niệm mục tiêu** → `run-time stack`, đã biết trống | **4 bước** gồm `Stack ADT` → `activation record` → `return address` → `run-time stack`. |
| **Một tài liệu** → `1-ListDataStructures.pptx`, tắt bổ sung tiên quyết ngoài tài liệu | **52 khái niệm** khớp giữa danh sách của tài liệu trong API đồ thị và các bước trong bản xem trước. |

Để demo luồng đầy đủ với `run-time stack`, tạo lộ trình, đánh dấu hoàn thành một bước mở khóa, quan sát tiến độ và các giai đoạn, rồi tải lại trang để kiểm tra dữ liệu đã lưu. Muốn kiểm tra riêng chế độ tài liệu, đổi giữa hai tài liệu và đối chiếu danh sách **Khái niệm bạn đã biết** trước khi tạo.

## 7. Xử lý lỗi thường gặp

| Triệu chứng | Kiểm tra hoặc xử lý |
| --- | --- |
| Không thấy tài liệu trong danh sách | Kiểm tra nguồn học đang chọn và trạng thái xử lý. Biểu mẫu chỉ tải tài liệu `COMPLETED`. |
| Tài liệu có mặt nhưng danh sách khái niệm trống | Bỏ lọc **Chỉ hiện khái niệm đã chọn** và xóa từ khóa tìm kiếm. Nếu vẫn trống, đối chiếu `document_ids` hoặc bản xem trước với đúng `documentId`. Tài liệu đã xử lý có thể không còn khái niệm đang hoạt động. |
| Lộ trình tài liệu dài hơn số khái niệm trong tài liệu | Kiểm tra tùy chọn bổ sung tiên quyết ngoài tài liệu. Các bước thêm có nhãn **Ngoài tài liệu**. |
| Đồ thị đã thay đổi trong lúc tạo | Lỗi `LEARNING_PATH_003` yêu cầu tải lại tùy chọn và thử lại với phiên bản hiện tại. |
| Không còn khái niệm để tạo | Lỗi `LEARNING_PATH_002` có thể xuất hiện khi mục tiêu và các tiên quyết đã được xem là đã biết hoặc tập khái niệm của phạm vi rỗng. Hộp thoại cho phép điều chỉnh lựa chọn hoặc **Học lại** với `knownConceptIds: []`. Học lại áp dụng cho lộ trình mới và giữ hồ sơ đã nắm vững. |
| Đồ thị có chu trình | Kiểm tra các cạnh tiên quyết được báo trong phản hồi của AI core. Cần xử lý chu trình trước khi tính lại phần đồ thị đang xung đột. |
| Bước học bị khóa | Hoàn thành toàn bộ bước ở các giai đoạn trước. API trả `LEARNING_PATH_005` nếu gửi cập nhật quá sớm. |
| Lộ trình cũ thiếu dữ liệu giai đoạn | Các bước vẫn có thể xem. API trả `LEARNING_PATH_008` khi cập nhật và yêu cầu tạo lộ trình mới. |

## 8. Vị trí mã nguồn và kiểm thử

| Phần | Tệp tham chiếu |
| --- | --- |
| Frontend | Trong repo `FE/edugraph-fe`, xem `src/features/learning-path/pages/LearningPath.tsx`, `hooks/useLearningPathOptions.ts`, `utils/knownConceptScope.ts` và `components/LearningPathResult.tsx`. Ba đường dẫn sau nằm trong cùng thư mục tính năng `src/features/learning-path/`. |
| API Java | [LearningPathController](core-service/src/main/java/fu/coreservice/controller/LearningPathController.java) và [AiLearningPathController](core-service/src/main/java/fu/coreservice/controller/AiLearningPathController.java). |
| Tạo và lưu tiến độ | [LearningPathServiceImpl](core-service/src/main/java/fu/coreservice/service/impl/LearningPathServiceImpl.java). |
| Phạm vi và đồ thị | [Dịch vụ tạo lộ trình](edugraph-ai-core/app/services/learning_paths.py), [truy vấn Neo4j](edugraph-ai-core/app/db/queries/learning_paths.py) và [nạp đồ thị](edugraph-ai-core/app/retrieval/graph_cache.py). |
| Tính giai đoạn và thứ tự | [Path engine](edugraph-ai-core/app/retrieval/path_engine.py). |
| Kiểm thử | Frontend `tests/learning-path.test.mjs`, Java [LearningPathServiceTest](core-service/src/test/java/fu/coreservice/service/LearningPathServiceTest.java) và Python [test_learning_path_plan.py](edugraph-ai-core/tests/test_learning_path_plan.py). |
