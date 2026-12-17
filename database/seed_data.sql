SET NAMES utf8mb4;
USE study_ai_db;

START TRANSACTION;

-- 1. Courses
INSERT INTO courses (id, name, academic_year, description, is_active) VALUES
(1, '1st Year B.Sc. in Artificial Intelligence Engineering (UNED)', '2026-2027',
 'First academic year covering algebra, logic, and AI foundations.', TRUE);

-- 2. Subjects
INSERT INTO subjects (id, course_id, name, code, teacher_name, semester, ects_credits, color_hex) VALUES
(1, 1, 'Algebraic Foundations for AI', '71011021', 'UNED Teaching Team', 1, 6.0, '#EF4444'),
(2, 1, 'Introduction to Artificial Intelligence', '71011088', 'UNED Teaching Team', 2, 6.0, '#10B981'),
(3, 1, 'Logic and Discrete Structures', '71011038', 'UNED Teaching Team', 1, 6.0, '#F59E0B');

-- 3. Study goals per subject (1:1)
INSERT INTO study_goals (subject_id, weekly_hours_target, target_score, notes) VALUES
(1, 6.0, 7.00, 'Math-heavy subject: prioritize daily matrix and vector practice.'),
(2, 4.0, 8.50, 'High affinity with programming background.'),
(3, 5.5, 7.50, 'Watch out for formal proofs and truth tables.');

-- 4. Exams (penalty_per_wrong = 0.33 simulates UNED MCQ penalty)
INSERT INTO exams (id, subject_id, name, exam_type, exam_date, duration_minutes, grade_weight, penalty_per_wrong, notes) VALUES
(1, 1, 'January On-Site Exam', 'final', '2027-01-25', 120, 80.00, 0.33, 'Non-programmable calculator allowed.'),
(2, 2, 'June On-Site Exam', 'final', '2027-06-02', 120, 75.00, 0.33, 'No printed material allowed.'),
(3, 3, 'January On-Site Exam', 'final', '2027-01-28', 120, 80.00, 0.33, 'Focus on logical equivalences and deduction.');

-- 5. Topics (includes pending topics with 0 sessions for testing LEFT JOIN)
INSERT INTO topics (id, exam_id, topic_number, title, description, difficulty, exam_weight, estimated_hours, status) VALUES
(1, 1, 1, 'Systems of Linear Equations and Matrices', 'Gaussian elimination, rank, determinants, and Rouche-Frobenius theorem.', 3, 20.00, 8.00, 'in_progress'),
(2, 1, 2, 'Vector Spaces and Subspaces', 'Linear independence, basis, dimension, and change of basis.', 5, 30.00, 14.00, 'in_progress'),
(3, 1, 3, 'Linear Maps and Diagonalization', 'Kernel, image, eigenvalues, and eigenvectors.', 4, 25.00, 12.00, 'pending'),
(4, 2, 1, 'Intelligent Agents and Heuristic Search (A*)', 'BFS, DFS, uniform cost, greedy search, and admissible heuristics.', 2, 25.00, 6.00, 'in_progress'),
(5, 3, 1, 'Propositional Logic and Truth Tables', 'Connectives, tautologies, normal forms, and logical equivalences.', 4, 25.00, 9.00, 'in_progress'),
(6, 3, 2, 'First-Order Predicate Logic', 'Quantifiers, interpretations, and natural deduction.', 5, 30.00, 15.00, 'pending');

-- 6. Study materials (1 processed example with structured sections, 1 pending)
INSERT INTO study_materials (
    id, topic_id, title, file_type, file_path, page_count, file_size_kb,
    extracted_text, summary_simple, key_concepts, exam_traps, self_check_questions, status
) VALUES
(1, 1, 'Unit 1 - Matrices and Gaussian Elimination', 'PDF', 'uploads/algebra_unit1_matrices.pdf', 38, 1448,
 'A system of linear equations Ax = b can be represented by its augmented matrix [A|b]. Elementary row operations preserve the solution set...',
 'Think of a matrix as a compact recipe table: each row is an equation and each column tracks the exact weight of one variable. Gaussian elimination combines rows to turn the table into a staircase so you can read the answers from bottom to top.',
 '- Augmented matrix: [A|b]\n- Elementary row operations: swap rows, scale a row by a non-zero number, add a multiple of one row to another.\n- Rouche-Frobenius theorem: compare rank(A), rank([A|b]), and number of unknowns n.',
 '- Confusing incompatible systems (rank(A) != rank([A|b])) with infinite solutions (rank(A) = rank([A|b]) < n).\n- Forgetting to apply row operations to the last column b as well.',
 '1. When does a homogeneous system Ax = 0 have non-trivial solutions?\n2. Does swapping two rows change the determinant sign?\n3. What condition guarantees a unique solution?',
 'processed'),
(2, 4, 'Unit 1 - Heuristic Search Slides', 'PPTX', 'uploads/intro_ai_unit1_search.pptx', 45, 2845,
 NULL, NULL, NULL, NULL, NULL, 'pending');

-- 7. Personal notes (first note is linked directly to page 12 of material 1)
INSERT INTO user_notes (id, topic_id, material_id, page_number, title, content, is_pinned) VALUES
(1, 1, 1, 12, 'Gaussian Elimination Checklist',
 '- Check pivot is non-zero before dividing.\n- Count pivots in both A and [A|b].\n- Plug solution back into the first original equation to verify.', TRUE),
(2, 5, NULL, NULL, 'Logic Equivalences Cheat Sheet',
 '- p -> q equals not p or q.\n- De Morgan: not (p and q) equals not p or not q.\n- Check biconditional truth values carefully.', FALSE),
(3, 2, NULL, NULL, 'Doubts on Subspace Basis',
 '- Revisit how to prove a subset is closed under addition and scalar multiplication.\n- Practice Steinitz exchange lemma examples.', FALSE);

-- 8. Tags
INSERT INTO tags (id, name, color_hex) VALUES
(1, 'formula', '#3B82F6'),
(2, 'exam-trap', '#EF4444'),
(3, 'doubt', '#F59E0B'),
(4, 'cheat-sheet', '#10B981');

-- 9. Note-Tag links (N:M)
INSERT INTO note_tags (note_id, tag_id) VALUES
(1, 1),
(1, 2),
(2, 4),
(3, 3);

-- 10. Study techniques library
INSERT INTO study_techniques (
    id, name, short_summary, description, when_to_use,
    work_minutes, break_minutes, long_break_minutes, cycles_before_long_break
) VALUES
(1, 'Pomodoro Technique', 'High-focus intervals followed by short breaks.',
 'Divide study time into 25-minute distraction-free blocks followed by a 5-minute rest. Take a longer break after 4 cycles.',
 'Best when starting a dense topic or overcoming procrastination.', 25, 5, 15, 4),
(2, 'Feynman Technique', 'Master complex ideas by explaining them in plain language.',
 'Write an explanation as if teaching someone without a technical background, spot where you get stuck, and revisit the notes.',
 'Best for abstract theory, theorems, and formal definitions.', 40, 10, 20, 3),
(3, 'Active Recall', 'Retrieve knowledge from memory instead of passively rereading.',
 'Close your notes and answer exam-style questions or rewrite formulas from memory before checking the solution.',
 'Best when reviewing topics you already read once.', 30, 5, 15, 4),
(4, 'Deep Work', 'Extended focus blocks for heavy math and coding.',
 '50 minutes of uninterrupted deep focus followed by 10 minutes of recovery to stay in problem-solving flow.',
 'Best for algebra proofs, algorithm exercises, and mock exams.', 50, 10, 25, 2),
(5, 'Spaced Repetition', 'Short reviews right before forgetting occurs.',
 'Target high-risk topics and past test mistakes in 20-minute sprints to lock information into long-term memory.',
 'Best for topics marked high risk by the ML model.', 20, 5, 10, 4);

-- 11. Study sessions
INSERT INTO study_sessions (
    topic_id, technique_id, started_at, ended_at,
    duration_minutes, focus_level, completed_cycle, notes
) VALUES
(1, 1, '2026-12-08 17:00:00', '2026-12-08 17:50:00', 50, 4, TRUE, '2 Pomodoro cycles on matrix operations'),
(1, 3, '2026-12-11 18:00:00', '2026-12-11 18:30:00', 30, 5, TRUE, 'Active recall proofs for Rouche-Frobenius'),
(2, 4, '2026-12-13 16:30:00', '2026-12-13 17:20:00', 50, 3, TRUE, 'Basis and dimension exercises'),
(4, 4, '2026-12-14 19:00:00', '2026-12-14 19:50:00', 50, 5, TRUE, 'BFS, DFS and A* heuristics'),
(5, 2, '2026-12-15 17:15:00', '2026-12-15 17:55:00', 40, 4, TRUE, 'Feynman breakdown of tautologies'),
(5, 1, '2026-12-16 18:00:00', '2026-12-16 18:25:00', 25, 4, TRUE, 'Truth table practice drill');

-- 12. Daily study tasks (1 completed, 4 pending -> shown in v_pending_tasks)
INSERT INTO study_tasks (topic_id, title, due_date, priority, is_completed) VALUES
(1, 'Review Rouche-Frobenius classification cases', '2026-12-18', 'medium', TRUE),
(2, 'Solve 5 linear independence exercises', '2026-12-19', 'high', FALSE),
(3, 'Upload Unit 3 Linear Maps PDF', '2026-12-21', 'medium', FALSE),
(4, 'Process Heuristic Search PPTX slides', '2026-12-22', 'low', FALSE),
(5, 'Finish truth tables practice sheet', '2026-12-20', 'high', FALSE);

-- 13. Question bank (14 questions; Q14 has only 3 options to test option_d NULL)
INSERT INTO questions (
    id, topic_id, question_text, option_a, option_b, option_c, option_d,
    correct_option, explanation, difficulty, source
) VALUES
-- Topic 1 (Matrices & Systems)
(1, 1, 'When does Ax = b have a unique solution (n unknowns)?',
 'rank(A) = rank([A|b]) = n', 'rank(A) < rank([A|b])', 'rank(A) = rank([A|b]) < n', 'det(A) = 0', 'A',
 'By Rouche-Frobenius, uniqueness requires equal ranks matching the number of unknowns.', 2, 'Manual'),
(2, 1, 'What happens to det(A) when you swap two rows of A?',
 'Stays the same', 'Changes sign', 'Becomes zero', 'Doubles', 'B',
 'Swapping two rows multiplies the determinant by -1.', 2, 'Manual'),
(3, 1, 'A homogeneous system Ax = 0 always has:',
 'No solution', 'Infinite solutions', 'At least the trivial solution x = 0', 'Unique non-zero solution', 'C',
 'Substituting x = 0 always satisfies Ax = 0.', 2, 'Manual'),
(4, 1, 'If det(A) = 0 for a square matrix A, then A is:',
 'Non-invertible (singular)', 'Orthogonal', 'Always diagonal', 'The identity matrix', 'A',
 'A square matrix has an inverse if and only if its determinant is non-zero.', 3, 'Manual'),
(5, 1, 'Which row operation is NOT elementary?',
 'Swapping two rows', 'Scaling a row by 3', 'Adding 2x row 1 to row 2', 'Multiplying a row by 0', 'D',
 'Scaling by zero loses information and is not reversible.', 3, 'Manual'),
-- Topic 2 (Vector Spaces)
(6, 2, 'Every subset of R^n that is a vector subspace must contain:',
 'Unit vector (1,0,...,0)', 'The zero vector', 'At least 2 vectors', 'Only positive entries', 'B',
 'All vector subspaces must contain the additive identity (zero vector).', 2, 'Manual'),
(7, 2, 'What is the dimension of a vector space?',
 'Number of elements in the space', 'Largest entry of any vector', 'Number of vectors in any basis', 'Number of rows in a system', 'C',
 'Every basis of a finite-dimensional vector space has the same size, called its dimension.', 3, 'Manual'),
(8, 2, 'Three vectors in R^2 are always:',
 'Linearly dependent', 'Linearly independent', 'A basis of R^2', 'Orthogonal', 'A',
 'You cannot have more linearly independent vectors than the dimension of the space.', 4, 'Manual'),
-- Topic 4 (Intelligent Agents & Search)
(9, 4, 'Which condition ensures A* finds an optimal solution in tree search?',
 'Admissible heuristic h(n) <= h*(n)', 'Zero branching factor', 'Depth-first expansion', 'Negative edge costs', 'A',
 'An admissible heuristic never overestimates the true cost to the goal.', 2, 'Manual'),
(10, 4, 'Which data structure does Breadth-First Search (BFS) use?',
 'Stack (LIFO)', 'Queue (FIFO)', 'Hash table only', 'Binary heap only', 'B',
 'BFS explores nodes level by level using a FIFO queue.', 1, 'Manual'),
(11, 4, 'Which search uses the least memory on very deep trees?',
 'BFS', 'Uniform Cost Search', 'DFS', 'A*', 'C',
 'DFS only stores the current path and unexplored siblings.', 2, 'Manual'),
-- Topic 5 (Propositional Logic)
(12, 5, 'Which expression is logically equivalent to p -> q?',
 'p and not q', 'p or q', 'not p or q', 'not p and q', 'C',
 'An implication is false only when p is true and q is false.', 2, 'Manual'),
(13, 5, 'By De Morgan laws, not (p and q) is equivalent to:',
 'not p or not q', 'not p and not q', 'p or q', 'p -> not q', 'A',
 'Negating a conjunction turns it into a disjunction of negated literals.', 3, 'Manual'),
(14, 5, 'A formula that is TRUE under every truth assignment is a:',
 'Contradiction', 'Tautology', 'Contingency', NULL, 'B',
 'A tautology always evaluates to true regardless of variable values.', 2, 'Manual');

-- 14. Completed assessments (score = (correct - wrong * 0.33) / total * 10)
INSERT INTO assessments (
    id, exam_id, topic_id, title, taken_at, total_questions,
    correct_answers, wrong_answers, blank_answers, score_over_10, duration_seconds
) VALUES
(1, 1, 1, 'Matrices Quiz #1', '2026-12-09 19:00:00', 5, 3, 1, 1, 5.34, 420),
(2, 1, 1, 'Matrices Quiz #2', '2026-12-12 19:15:00', 5, 4, 1, 0, 7.34, 360),
(3, 1, 2, 'Vector Spaces Check', '2026-12-13 18:00:00', 3, 1, 1, 1, 2.23, 390),
(4, 2, 4, 'Search Algorithms Quick Test', '2026-12-15 20:00:00', 3, 3, 0, 0, 10.00, 180),
(5, 3, 5, 'Propositional Logic Drill', '2026-12-16 19:30:00', 3, 2, 1, 0, 5.57, 290),
(6, 1, NULL, 'Algebra Partial Mock Exam (Topics 1-2)', '2026-12-16 21:00:00', 4, 2, 1, 1, 4.18, 480);

-- 15. Individual answers (23 rows matching counts and durations in assessments)
INSERT INTO assessment_answers (assessment_id, question_id, selected_option, is_correct, time_spent_seconds) VALUES
-- Assessment 1: 3 correct, 1 wrong, 1 blank (420s)
(1, 1, 'A', TRUE, 70),
(1, 2, 'B', TRUE, 65),
(1, 3, 'C', TRUE, 85),
(1, 4, 'B', FALSE, 110),
(1, 5, NULL, FALSE, 90),
-- Assessment 2: 4 correct, 1 wrong, 0 blank (360s)
(2, 1, 'A', TRUE, 60),
(2, 2, 'B', TRUE, 55),
(2, 3, 'C', TRUE, 65),
(2, 4, 'A', TRUE, 80),
(2, 5, 'A', FALSE, 100),
-- Assessment 3: 1 correct, 1 wrong, 1 blank (390s)
(3, 6, 'B', TRUE, 95),
(3, 7, 'A', FALSE, 150),
(3, 8, NULL, FALSE, 145),
-- Assessment 4: 3 correct, 0 wrong, 0 blank (180s)
(4, 9, 'A', TRUE, 60),
(4, 10, 'B', TRUE, 55),
(4, 11, 'C', TRUE, 65),
-- Assessment 5: 2 correct, 1 wrong, 0 blank (290s)
(5, 12, 'C', TRUE, 80),
(5, 13, 'D', FALSE, 125),
(5, 14, 'B', TRUE, 85),
-- Assessment 6 (full mock across topics 1 and 2): 2 correct, 1 wrong, 1 blank (480s)
(6, 1, 'A', TRUE, 95),
(6, 2, 'B', TRUE, 85),
(6, 6, 'A', FALSE, 160),
(6, 7, NULL, FALSE, 140);

-- 16. Initial AI predictions sample (placeholder until Phase 3 Scikit-learn runs)
INSERT INTO ai_predictions (
    topic_id, predicted_at, readiness_pct, predicted_score,
    risk_level, recommended_minutes, reason, model_name
) VALUES
(1, '2026-12-16 22:00:00', 72.50, 7.20, 'low', 30, 'Improving test score from 5.34 to 7.34 with solid focus.', 'SeedSample'),
(2, '2026-12-16 22:00:00', 28.00, 3.10, 'high', 90, 'High difficulty (5/5), low test score (2.23), high exam weight.', 'SeedSample'),
(3, '2026-12-16 22:00:00', 5.00, 0.50, 'high', 60, 'No study sessions or assessments recorded yet.', 'SeedSample'),
(4, '2026-12-16 22:00:00', 89.00, 8.90, 'low', 20, 'Strong test score (10.00) and exam is further away.', 'SeedSample'),
(5, '2026-12-16 22:00:00', 56.00, 5.80, 'medium', 45, 'Decent progress, review De Morgan laws to reduce mistakes.', 'SeedSample'),
(6, '2026-12-16 22:00:00', 5.00, 0.50, 'high', 75, 'High difficulty (5/5) and not started yet.', 'SeedSample');

COMMIT;