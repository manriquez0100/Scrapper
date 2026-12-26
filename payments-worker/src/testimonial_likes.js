import {PublicError} from './domain.js';

const validId = value => /^comment-(?:[1-9]|1\d|2[0-5])$/.test(value);
const prefix = mode => mode === 'test' ? 'test_' : '';

export async function testimonialLikes(db, mode) {
  const summary = await db.get(prefix(mode) + 'testimonial_likes/summary');
  return summary?.counts || {};
}

export async function likeTestimonial(db, owner, id, mode) {
  if (!validId(id)) throw new PublicError('Comentario inválido.', 422);
  const likes = prefix(mode) + 'testimonial_likes/summary';
  const vote = prefix(mode) + 'testimonial_votes/' + id + '_' + owner;
  try {
    const count = db.write(likes, {id:'summary'}, undefined, true);
    count.updateTransforms = [{fieldPath:'counts.`' + id + '`',increment:{integerValue:'1'}}];
    await db.call(':commit', {writes:[
      db.write(vote, {testimonialId:id,ownerId:owner}, {exists:false}),
      count
    ]});
    return {liked:true};
  } catch(error) {
    if(error.status !== 409 || !await db.get(vote)) throw error;
    return {liked:true};
  }
}
