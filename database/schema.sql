SET NAMES utf8mb4;

CREATE DATABASE IF NOT EXISTS study_ai_db
    CHARACTER SET utf8mb4
    COLLATE utf8mb4_unicode_ci;

USE study_ai_db;

-- 1. Courses / academic years (1st year, 2nd year, certifications, etc.)
CREATE TABLE courses (
    id INT AUTO_INCREMENT PRIMARY KEY,
    name VARCHAR(120) NOT NULL,
    academic_year VARCHAR(20) NOT NULL,
    description TEXT,
    is_active BOOLEAN NOT NULL DEFAULT TRUE,
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
    UNIQUE (name, academic_year)
) ENGINE=InnoDB;

-- 2. Subjects inside a course
CREATE TABLE subjects (
    id INT AUTO_INCREMENT PRIMARY KEY,
    course_id INT NOT NULL,
    name VARCHAR(120) NOT NULL,
    code VARCHAR(30),
    teacher_name VARCHAR(100),
    semester TINYINT CHECK (semester IN (1, 2)),
    ects_credits DECIMAL(4,1) NOT NULL DEFAULT 6.0 CHECK (ects_credits > 0),
    color_hex VARCHAR(7) NOT NULL DEFAULT '#3B82F6',
    UNIQUE (course_id, name),
    FOREIGN KEY (course_id) REFERENCES courses(id) ON DELETE CASCADE
) ENGINE=InnoDB;

-- 3. Study goals per subject (1:1 relationship)
CREATE TABLE study_goals (
    id INT AUTO_INCREMENT PRIMARY KEY,
    subject_id INT NOT NULL UNIQUE,
    weekly_hours_target DECIMAL(4,1) NOT NULL CHECK (weekly_hours_target > 0),
    target_score DECIMAL(4,2) NOT NULL DEFAULT 7.00 CHECK (target_score BETWEEN 0 AND 10),
    notes VARCHAR(255),
    FOREIGN KEY (subject_id) REFERENCES subjects(id) ON DELETE CASCADE
) ENGINE=InnoDB;

-- 4. Exams / calls per subject (penalty_per_wrong: e.g. 0.33 in UNED tests)
CREATE TABLE exams (
    id INT AUTO_INCREMENT PRIMARY KEY,
    subject_id INT NOT NULL,
    name VARCHAR(100) NOT NULL,
    exam_type ENUM('midterm', 'final', 'retake', 'quiz', 'assignment') NOT NULL DEFAULT 'final',
    exam_date DATE NOT NULL,
    duration_minutes INT NOT NULL DEFAULT 120 CHECK (duration_minutes > 0),
    grade_weight DECIMAL(5,2) NOT NULL DEFAULT 100.00 CHECK (grade_weight BETWEEN 0 AND 100),
    penalty_per_wrong DECIMAL(4,2) NOT NULL DEFAULT 0.00 CHECK (penalty_per_wrong >= 0),
    notes VARCHAR(255),
    UNIQUE (subject_id, name),
    FOREIGN KEY (subject_id) REFERENCES subjects(id) ON DELETE CASCADE
) ENGINE=InnoDB;

-- 5. Study topics (main unit for progress tracking and Scikit-learn)
CREATE TABLE topics (
    id INT AUTO_INCREMENT PRIMARY KEY,
    exam_id INT NOT NULL,
    topic_number INT NOT NULL CHECK (topic_number > 0),
    title VARCHAR(160) NOT NULL,
    description TEXT,
    difficulty TINYINT NOT NULL DEFAULT 3 CHECK (difficulty BETWEEN 1 AND 5),
    exam_weight DECIMAL(5,2) NOT NULL DEFAULT 10.00 CHECK (exam_weight BETWEEN 0 AND 100),
    estimated_hours DECIMAL(5,2) CHECK (estimated_hours > 0),
    status ENUM('pending', 'in_progress', 'mastered') NOT NULL DEFAULT 'pending',
    UNIQUE (exam_id, topic_number),
    FOREIGN KEY (exam_id) REFERENCES exams(id) ON DELETE CASCADE
) ENGINE=InnoDB;

-- 6. Uploaded PDF/PPTX/TXT files and structured AI study guides
CREATE TABLE study_materials (
    id INT AUTO_INCREMENT PRIMARY KEY,
    topic_id INT NOT NULL,
    title VARCHAR(160) NOT NULL,
    file_type ENUM('PDF', 'PPTX', 'TXT') NOT NULL,
    file_path VARCHAR(500) NOT NULL,
    page_count INT CHECK (page_count > 0),
    file_size_kb INT CHECK (file_size_kb >= 0),
    extracted_text LONGTEXT,
    summary_simple LONGTEXT,
    key_concepts LONGTEXT,
    exam_traps LONGTEXT,
    self_check_questions LONGTEXT,
    status ENUM('pending', 'processed', 'error') NOT NULL DEFAULT 'pending',
    error_message TEXT,
    uploaded_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
    FOREIGN KEY (topic_id) REFERENCES topics(id) ON DELETE CASCADE
) ENGINE=InnoDB;

-- 7. Personal notes (optionally linked to a material and page/slide number)
CREATE TABLE user_notes (
    id INT AUTO_INCREMENT PRIMARY KEY,
    topic_id INT NOT NULL,
    material_id INT,
    page_number INT CHECK (page_number > 0),
    title VARCHAR(150) NOT NULL DEFAULT 'My Notes',
    content LONGTEXT,
    is_pinned BOOLEAN NOT NULL DEFAULT FALSE,
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
    FOREIGN KEY (topic_id) REFERENCES topics(id) ON DELETE CASCADE,
    FOREIGN KEY (material_id) REFERENCES study_materials(id) ON DELETE SET NULL
) ENGINE=InnoDB;

-- 8. Reusable tags for notes
CREATE TABLE tags (
    id INT AUTO_INCREMENT PRIMARY KEY,
    name VARCHAR(40) NOT NULL UNIQUE,
    color_hex VARCHAR(7) NOT NULL DEFAULT '#6B7280'
) ENGINE=InnoDB;

-- 9. Junction table between notes and tags (N:M relationship)
CREATE TABLE note_tags (
    note_id INT NOT NULL,
    tag_id INT NOT NULL,
    PRIMARY KEY (note_id, tag_id),
    FOREIGN KEY (note_id) REFERENCES user_notes(id) ON DELETE CASCADE,
    FOREIGN KEY (tag_id) REFERENCES tags(id) ON DELETE CASCADE
) ENGINE=InnoDB;

-- 10. Study techniques library (for web guide and C# timer presets)
CREATE TABLE study_techniques (
    id INT AUTO_INCREMENT PRIMARY KEY,
    name VARCHAR(80) NOT NULL UNIQUE,
    short_summary VARCHAR(255) NOT NULL,
    description TEXT NOT NULL,
    when_to_use VARCHAR(255),
    work_minutes INT NOT NULL DEFAULT 25 CHECK (work_minutes > 0),
    break_minutes INT NOT NULL DEFAULT 5 CHECK (break_minutes >= 0),
    long_break_minutes INT NOT NULL DEFAULT 15 CHECK (long_break_minutes >= 0),
    cycles_before_long_break TINYINT NOT NULL DEFAULT 4 CHECK (cycles_before_long_break > 0)
) ENGINE=InnoDB;

-- 11. Real study sessions logged from the C# desktop app
CREATE TABLE study_sessions (
    id INT AUTO_INCREMENT PRIMARY KEY,
    topic_id INT NOT NULL,
    technique_id INT,
    started_at DATETIME NOT NULL,
    ended_at DATETIME,
    duration_minutes INT NOT NULL CHECK (duration_minutes > 0),
    focus_level TINYINT NOT NULL DEFAULT 3 CHECK (focus_level BETWEEN 1 AND 5),
    completed_cycle BOOLEAN NOT NULL DEFAULT TRUE,
    notes VARCHAR(255),
    CHECK (ended_at IS NULL OR ended_at >= started_at),
    FOREIGN KEY (topic_id) REFERENCES topics(id) ON DELETE CASCADE,
    FOREIGN KEY (technique_id) REFERENCES study_techniques(id) ON DELETE SET NULL
) ENGINE=InnoDB;

-- 12. Daily study tasks / checklist
CREATE TABLE study_tasks (
    id INT AUTO_INCREMENT PRIMARY KEY,
    topic_id INT NOT NULL,
    title VARCHAR(160) NOT NULL,
    due_date DATE,
    priority ENUM('low', 'medium', 'high') NOT NULL DEFAULT 'medium',
    is_completed BOOLEAN NOT NULL DEFAULT FALSE,
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    FOREIGN KEY (topic_id) REFERENCES topics(id) ON DELETE CASCADE
) ENGINE=InnoDB;

-- 13. Question bank for mock tests (option_d nullable for 3-option tests)
CREATE TABLE questions (
    id INT AUTO_INCREMENT PRIMARY KEY,
    topic_id INT NOT NULL,
    question_text TEXT NOT NULL,
    option_a VARCHAR(255) NOT NULL,
    option_b VARCHAR(255) NOT NULL,
    option_c VARCHAR(255) NOT NULL,
    option_d VARCHAR(255),
    correct_option ENUM('A', 'B', 'C', 'D') NOT NULL,
    explanation TEXT,
    difficulty TINYINT NOT NULL DEFAULT 3 CHECK (difficulty BETWEEN 1 AND 5),
    source VARCHAR(100) NOT NULL DEFAULT 'Manual',
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    FOREIGN KEY (topic_id) REFERENCES topics(id) ON DELETE CASCADE
) ENGINE=InnoDB;

-- 14. Completed tests (topic_id NULL means full exam mock test)
CREATE TABLE assessments (
    id INT AUTO_INCREMENT PRIMARY KEY,
    exam_id INT NOT NULL,
    topic_id INT,
    title VARCHAR(150),
    taken_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
    total_questions INT NOT NULL CHECK (total_questions > 0),
    correct_answers INT NOT NULL DEFAULT 0 CHECK (correct_answers >= 0),
    wrong_answers INT NOT NULL DEFAULT 0 CHECK (wrong_answers >= 0),
    blank_answers INT NOT NULL DEFAULT 0 CHECK (blank_answers >= 0),
    score_over_10 DECIMAL(4,2) NOT NULL CHECK (score_over_10 BETWEEN 0 AND 10),
    duration_seconds INT NOT NULL DEFAULT 0 CHECK (duration_seconds >= 0),
    CHECK (correct_answers + wrong_answers + blank_answers = total_questions),
    FOREIGN KEY (exam_id) REFERENCES exams(id) ON DELETE CASCADE,
    FOREIGN KEY (topic_id) REFERENCES topics(id) ON DELETE SET NULL
) ENGINE=InnoDB;

-- 15. User answer for each question in an assessment
CREATE TABLE assessment_answers (
    id INT AUTO_INCREMENT PRIMARY KEY,
    assessment_id INT NOT NULL,
    question_id INT NOT NULL,
    selected_option ENUM('A', 'B', 'C', 'D'),
    is_correct BOOLEAN NOT NULL DEFAULT FALSE,
    time_spent_seconds INT NOT NULL DEFAULT 0 CHECK (time_spent_seconds >= 0),
    UNIQUE (assessment_id, question_id),
    FOREIGN KEY (assessment_id) REFERENCES assessments(id) ON DELETE CASCADE,
    FOREIGN KEY (question_id) REFERENCES questions(id) ON DELETE CASCADE
) ENGINE=InnoDB;

-- 16. History of Scikit-learn predictions per topic
CREATE TABLE ai_predictions (
    id INT AUTO_INCREMENT PRIMARY KEY,
    topic_id INT NOT NULL,
    predicted_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
    readiness_pct DECIMAL(5,2) NOT NULL CHECK (readiness_pct BETWEEN 0 AND 100),
    predicted_score DECIMAL(4,2) CHECK (predicted_score BETWEEN 0 AND 10),
    risk_level ENUM('low', 'medium', 'high') NOT NULL,
    recommended_minutes INT NOT NULL DEFAULT 0 CHECK (recommended_minutes >= 0),
    reason VARCHAR(255),
    model_name VARCHAR(80) NOT NULL DEFAULT 'RandomForest',
    FOREIGN KEY (topic_id) REFERENCES topics(id) ON DELETE CASCADE
) ENGINE=InnoDB;

-- View 1: total study time per topic (uses full table names for readability)
CREATE OR REPLACE VIEW v_topic_study_hours AS
SELECT
    courses.name AS course_name,
    subjects.name AS subject_name,
    exams.name AS exam_name,
    exams.exam_date,
    topics.id AS topic_id,
    topics.topic_number,
    topics.title AS topic_title,
    topics.difficulty,
    topics.exam_weight,
    topics.status,
    COUNT(study_sessions.id) AS total_sessions,
    COALESCE(SUM(study_sessions.duration_minutes), 0) AS total_minutes,
    ROUND(COALESCE(SUM(study_sessions.duration_minutes), 0) / 60, 2) AS total_hours,
    ROUND(AVG(study_sessions.focus_level), 2) AS avg_focus_level,
    MAX(study_sessions.started_at) AS last_studied_at
FROM topics
JOIN exams ON topics.exam_id = exams.id
JOIN subjects ON exams.subject_id = subjects.id
JOIN courses ON subjects.course_id = courses.id
LEFT JOIN study_sessions ON study_sessions.topic_id = topics.id
GROUP BY
    courses.name,
    subjects.name,
    exams.name,
    exams.exam_date,
    topics.id,
    topics.topic_number,
    topics.title,
    topics.difficulty,
    topics.exam_weight,
    topics.status;

-- View 2: test scores per topic (excludes full exam mocks where topic_id IS NULL)
CREATE OR REPLACE VIEW v_topic_scores AS
SELECT
    subjects.name AS subject_name,
    exams.name AS exam_name,
    topics.id AS topic_id,
    topics.topic_number,
    topics.title AS topic_title,
    COUNT(assessments.id) AS total_tests,
    ROUND(AVG(assessments.score_over_10), 2) AS avg_score_over_10,
    MAX(assessments.score_over_10) AS best_score_over_10,
    MAX(assessments.taken_at) AS last_test_at
FROM topics
JOIN exams ON topics.exam_id = exams.id
JOIN subjects ON exams.subject_id = subjects.id
LEFT JOIN assessments ON assessments.topic_id = topics.id
GROUP BY
    subjects.name,
    exams.name,
    topics.id,
    topics.topic_number,
    topics.title;

-- View 3: pending tasks list for the dashboard
CREATE OR REPLACE VIEW v_pending_tasks AS
SELECT
    study_tasks.id AS task_id,
    subjects.name AS subject_name,
    exams.name AS exam_name,
    topics.topic_number,
    topics.title AS topic_title,
    study_tasks.title AS task_title,
    study_tasks.due_date,
    study_tasks.priority
FROM study_tasks
JOIN topics ON study_tasks.topic_id = topics.id
JOIN exams ON topics.exam_id = exams.id
JOIN subjects ON exams.subject_id = subjects.id
WHERE study_tasks.is_completed = FALSE;