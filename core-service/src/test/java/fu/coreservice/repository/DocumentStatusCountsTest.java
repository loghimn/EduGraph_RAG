package fu.coreservice.repository;

import fu.coreservice.entity.Course;
import fu.coreservice.entity.Document;
import fu.coreservice.entity.UploadStatus;
import fu.coreservice.entity.User;
import org.hibernate.cfg.Configuration;
import org.junit.jupiter.api.Test;
import org.springframework.data.jpa.repository.support.JpaRepositoryFactory;

import java.util.UUID;

import static org.junit.jupiter.api.Assertions.assertEquals;

class DocumentStatusCountsTest {
    @Test
    void countsAllStatusesInOneStatementIncludingEmptyDataAndCancellation() {
        try (var factory = new Configuration()
                .addAnnotatedClass(User.class).addAnnotatedClass(Course.class).addAnnotatedClass(Document.class)
                .setProperty("hibernate.connection.driver_class", "org.h2.Driver")
                .setProperty("hibernate.connection.url", "jdbc:h2:mem:" + UUID.randomUUID())
                .setProperty("hibernate.hbm2ddl.auto", "create-drop")
                .setProperty("hibernate.hbm2ddl.halt_on_error", "true")
                .setProperty("hibernate.generate_statistics", "true")
                .buildSessionFactory();
             var em = factory.createEntityManager()) {
            var repository = new JpaRepositoryFactory(em).getRepository(DocumentRepository.class);
            assertCounts(repository, 0, 0, 0, 0);

            em.getTransaction().begin();
            Document failed = null;
            for (var status : UploadStatus.values()) {
                var document = Document.builder().docStatus(status).build();
                em.persist(document);
                if (status == UploadStatus.FAILED) failed = document;
            }
            em.getTransaction().commit();

            factory.getStatistics().clear();
            assertCounts(repository, UploadStatus.values().length, 1, 1, 1);
            assertEquals(1, factory.getStatistics().getPrepareStatementCount());

            em.getTransaction().begin();
            failed.setDocStatus(UploadStatus.CANCELLED);
            em.getTransaction().commit();
            factory.getStatistics().clear();
            assertCounts(repository, UploadStatus.values().length, 1, 0, 2);
            assertEquals(1, factory.getStatistics().getPrepareStatementCount());
        }
    }

    private void assertCounts(DocumentRepository repository, long total, long completed, long failed, long cancelled) {
        var counts = repository.countStatuses(UploadStatus.COMPLETED, UploadStatus.FAILED, UploadStatus.CANCELLED);
        assertEquals(total, counts.getTotal());
        assertEquals(completed, counts.getCompleted());
        assertEquals(failed, counts.getFailed());
        assertEquals(cancelled, counts.getCancelled());
    }
}
