import uuid
from typing import Any, List, Optional, Tuple
from sqlalchemy import or_
from sqlalchemy.orm import Session

from app.models.book import Book, BookChapter
from app.models.subject import Subject
from app.models.track import AcademicTrack

_UNSET = object()


def _validate_optional_track_id(
    db: Session, academic_track_id: Optional[uuid.UUID]
) -> Optional[uuid.UUID]:
    if academic_track_id is None:
        return None
    track = db.query(AcademicTrack).filter(AcademicTrack.id == academic_track_id).first()
    if not track:
        raise ValueError(f"Academic track with id {academic_track_id} does not exist.")
    return track.id


class BookNotFoundError(Exception):
    pass


class BookChapterNotFoundError(Exception):
    pass


COMPREHENSIVE_BOOK_GRADE = "جامع"

GRADE_NORMALIZATION = {
    "10": "10", "11": "11", "12": "12", "Konkur": "Konkur",
    "دهم": "10", "یازدهم": "11", "دوازدهم": "12",
    "konkur": "Konkur", "Graduate": "Konkur", "graduate": "Konkur",
    "فارغ‌التحصیل": "Konkur", "فارغ التحصیل": "Konkur", "پشت کنکور": "Konkur",
    "جامع": COMPREHENSIVE_BOOK_GRADE, "کتاب جامع": COMPREHENSIVE_BOOK_GRADE,
    "comprehensive": COMPREHENSIVE_BOOK_GRADE, "Comprehensive": COMPREHENSIVE_BOOK_GRADE,
    "jame": COMPREHENSIVE_BOOK_GRADE, "Jame": COMPREHENSIVE_BOOK_GRADE,
}


def normalize_grade(grade: Optional[str]) -> Optional[str]:
    if not grade:
        return None
    g = grade.strip()
    return GRADE_NORMALIZATION.get(g, g)


def get_grade_variants(grade: str) -> List[str]:
    norm = normalize_grade(grade)
    variants = [norm] if norm else []
    for k, v in GRADE_NORMALIZATION.items():
        if v == norm and k not in variants:
            variants.append(k)
    return variants


def sort_resources_for_student_grade(items: List[Any], student_grade: Optional[str]) -> List[Any]:
    """Order resources with the student's current grade first, then remaining grades ascending."""
    student_norm = normalize_grade(student_grade)

    def _sort_key(item: Any) -> Tuple[int, int]:
        item_norm = normalize_grade(getattr(item, "grade", None))
        is_match = 0 if (student_norm and item_norm == student_norm) else 1
        # Comprehensive ("جامع") books act like 10th grade for ordering while assignable to all grades.
        effective_norm = "10" if item_norm == COMPREHENSIVE_BOOK_GRADE else item_norm
        grade_order = int(effective_norm) if (effective_norm and effective_norm.isdigit()) else 99
        return (is_match, grade_order)

    return sorted(items, key=_sort_key)


def list_books(
    db: Session,
    subject_id: Optional[uuid.UUID] = None,
    grade: Optional[str] = None,
    track_id: Optional[uuid.UUID] = None,
    include_untracked: bool = True,
) -> List[Book]:
    query = db.query(Book)
    if subject_id:
        query = query.filter(Book.subject_id == subject_id)
    if grade:
        variants = get_grade_variants(grade)
        query = query.filter(Book.grade.in_(variants))
    if track_id:
        if include_untracked:
            query = query.filter(
                or_(Book.academic_track_id == track_id, Book.academic_track_id.is_(None))
            )
        else:
            query = query.filter(Book.academic_track_id == track_id)
    return query.order_by(Book.title).all()


def get_book_by_id(db: Session, book_id: uuid.UUID) -> Optional[Book]:
    return db.query(Book).filter(Book.id == book_id).first()


def _validate_book_grade_for_subject(subject: Optional[Subject], clean_grade: str) -> None:
    if not subject or not subject.grades_rel:
        return
    supported = [normalize_grade(sg.grade) for sg in subject.grades_rel]
    if clean_grade == COMPREHENSIVE_BOOK_GRADE:
        if any(g in supported for g in ("10", "11", "12", "Konkur", COMPREHENSIVE_BOOK_GRADE)):
            return
    if clean_grade not in supported:
        raise ValueError(
            f"Grade '{clean_grade}' is not supported by subject '{subject.name}'. Supported grades: {', '.join(subject.grades)}."
        )


def create_book(
    db: Session,
    subject_id: uuid.UUID,
    title: str,
    grade: str,
    description: Optional[str] = None,
    academic_track_id: Optional[uuid.UUID] = None,
) -> Book:
    subject = db.query(Subject).filter(Subject.id == subject_id).first()
    if not subject:
        raise ValueError(f"Subject with id {subject_id} does not exist.")

    clean_title = title.strip()
    clean_grade = normalize_grade(grade.strip())
    if not clean_title or not clean_grade:
        raise ValueError("Book title and grade are required.")

    _validate_book_grade_for_subject(subject, clean_grade)

    validated_track_id = _validate_optional_track_id(db, academic_track_id)

    book = Book(
        subject_id=subject_id,
        title=clean_title,
        grade=clean_grade,
        academic_track_id=validated_track_id,
        description=description.strip() if description else None,
    )
    db.add(book)
    db.commit()
    db.refresh(book)
    return book


def update_book(
    db: Session,
    book_id: uuid.UUID,
    title: str,
    grade: str,
    description: Optional[str] = None,
    academic_track_id: Any = _UNSET,
) -> Book:
    book = get_book_by_id(db, book_id)
    if not book:
        raise BookNotFoundError(f"Book with id {book_id} not found.")

    clean_title = title.strip()
    clean_grade = normalize_grade(grade.strip())
    if not clean_title or not clean_grade:
        raise ValueError("Book title and grade are required.")

    _validate_book_grade_for_subject(book.subject, clean_grade)

    if academic_track_id is not _UNSET:
        book.academic_track_id = _validate_optional_track_id(db, academic_track_id)

    book.title = clean_title
    book.grade = clean_grade
    book.description = description.strip() if description else None
    db.commit()
    db.refresh(book)
    return book


def delete_book(db: Session, book_id: uuid.UUID) -> None:
    book = get_book_by_id(db, book_id)
    if not book:
        raise BookNotFoundError(f"Book with id {book_id} not found.")
    db.delete(book)
    db.commit()


def get_book_chapter_by_id(db: Session, chapter_id: uuid.UUID) -> Optional[BookChapter]:
    return db.query(BookChapter).filter(BookChapter.id == chapter_id).first()


def create_book_chapter(
    db: Session,
    book_id: uuid.UUID,
    title: str,
    test_count: int,
    description: Optional[str] = None,
    display_order: int = 1,
) -> BookChapter:
    book = get_book_by_id(db, book_id)
    if not book:
        raise BookNotFoundError(f"Book with id {book_id} not found.")

    clean_title = title.strip()
    if not clean_title:
        raise ValueError("Chapter title cannot be empty.")
    if test_count < 0:
        raise ValueError("Test count cannot be negative.")

    chapter = BookChapter(
        book_id=book_id,
        title=clean_title,
        test_count=test_count,
        description=description.strip() if description else None,
        display_order=display_order,
    )
    db.add(chapter)
    db.commit()
    db.refresh(chapter)
    return chapter


def update_book_chapter(
    db: Session,
    chapter_id: uuid.UUID,
    title: str,
    test_count: int,
    description: Optional[str] = None,
    display_order: Optional[int] = None,
) -> BookChapter:
    chapter = get_book_chapter_by_id(db, chapter_id)
    if not chapter:
        raise BookChapterNotFoundError(f"Book chapter with id {chapter_id} not found.")

    clean_title = title.strip()
    if not clean_title:
        raise ValueError("Chapter title cannot be empty.")
    if test_count < 0:
        raise ValueError("Test count cannot be negative.")

    chapter.title = clean_title
    chapter.test_count = test_count
    chapter.description = description.strip() if description else None
    if display_order is not None:
        chapter.display_order = display_order
    db.commit()
    db.refresh(chapter)
    return chapter


def delete_book_chapter(db: Session, chapter_id: uuid.UUID) -> None:
    chapter = get_book_chapter_by_id(db, chapter_id)
    if not chapter:
        raise BookChapterNotFoundError(f"Book chapter with id {chapter_id} not found.")
    db.delete(chapter)
    db.commit()



