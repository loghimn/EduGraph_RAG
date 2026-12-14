package fu.coreservice.repository;

import fu.coreservice.entity.Document;
import fu.coreservice.entity.UploadStatus;
import org.springframework.data.domain.Page;
import org.springframework.data.domain.Pageable;
import org.springframework.data.jpa.repository.JpaRepository;
import org.springframework.data.jpa.repository.Lock;
import org.springframework.data.jpa.repository.Query;
import org.springframework.data.repository.query.Param;
import jakarta.persistence.LockModeType;
import org.springframework.stereotype.Repository;

import java.util.List;
import java.util.Optional;

@Repository
public interface DocumentRepository extends JpaRepository<Document, Long> {

    long countByDocStatus(UploadStatus status);

    interface StatusCounts {
        long getTotal();
        long getCompleted();
        long getFailed();
        long getCancelled();
    }

    @Query("""
            select count(d) as total,
                   coalesce(sum(case when d.docStatus = :completed then 1 else 0 end), 0) as completed,
                   coalesce(sum(case when d.docStatus = :failed then 1 else 0 end), 0) as failed,
                   coalesce(sum(case when d.docStatus = :cancelled then 1 else 0 end), 0) as cancelled
            from Document d
            """)
    StatusCounts countStatuses(@Param("completed") UploadStatus completed,
                               @Param("failed") UploadStatus failed,
                               @Param("cancelled") UploadStatus cancelled);

    @Lock(LockModeType.PESSIMISTIC_WRITE)
    @Query("select d from Document d where d.documentId = :id")
    Optional<Document> findForUpdate(@Param("id") Long documentId);

    Page<Document> findByCourseCourseId(Long courseId, Pageable pageable);
    Page<Document> findByCourseCourseIdAndDocStatus(Long courseId, UploadStatus docStatus, Pageable pageable);
    Optional<Document> findByDocumentIdAndCourseCourseId(Long documentId, Long courseId);
    List<Document> findByDocumentIdInAndCourseCourseId(List<Long> documentIds, Long courseId);
    List<Document> findByDocStatus(UploadStatus docStatus);

}
